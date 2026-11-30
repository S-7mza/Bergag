import asyncio
import zipfile

from src.api.routes import company_profile as cp
from src.ingestion.ao import dce_downloader


def test_auto_download_skips_when_zip_already_cached(tmp_path, monkeypatch):
    attachments = tmp_path / "attachments"
    attachments.mkdir()
    monkeypatch.setattr(dce_downloader, "ATTACHMENTS_CACHE_DIR", attachments)

    cached_zip = attachments / "tender_10001047164.zip"
    with zipfile.ZipFile(cached_zip, "w") as zf:
        zf.writestr("CPS.pdf", b"%PDF-1.4 sample")

    res = asyncio.run(
        dce_downloader.download_ao_dce_with_playwright(
            portal_id=10001047164,
            dce_url="https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=1047164",
        )
    )
    assert res.status == "already_cached"
    assert res.size_bytes > 0
    assert res.sha256 is not None and len(res.sha256) == 64


def test_auto_download_requires_company_profile(tmp_path, monkeypatch):
    attachments = tmp_path / "attachments"
    monkeypatch.setattr(dce_downloader, "ATTACHMENTS_CACHE_DIR", attachments)
    monkeypatch.setattr(cp, "COMPANY_PROFILE_PATH", tmp_path / "missing_profile.json")

    res = asyncio.run(
        dce_downloader.download_ao_dce_with_playwright(
            portal_id=10001099999,
            dce_url="https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=1099999",
        )
    )
    assert res.status == "missing_profile"
    assert "Profil entreprise incomplet" in (res.error_message or "")


def test_block_and_captcha_detection():
    assert dce_downloader._detect_block_or_captcha("<html><title>Accès refusé</title></html>", 433) == "blocked"
    assert dce_downloader._detect_block_or_captcha("<html></html>", 888) == "blocked"
    assert dce_downloader._detect_block_or_captcha("<html></html>", 403) == "blocked"
    assert dce_downloader._detect_block_or_captcha("<html><title>Accès refusé</title></html>", 200) == "blocked"
    assert dce_downloader._detect_block_or_captcha('<div class="g-recaptcha"></div>', 200) == "captcha"
    assert dce_downloader._detect_block_or_captcha("<html><body>OK</body></html>", 200) is None


def test_download_progress_stepper_transitions():
    dce_downloader._set_progress(10001066463, "form_fill", "running")
    prog = dce_downloader.get_download_progress(10001066463)
    assert prog["status"] == "running"
    assert prog["current_step_index"] == 4
    assert prog["total_steps"] == 6
    assert "4." in prog["current_step_label"]
    assert "5." in prog["next_step_label"]
    assert prog["steps"][0]["status"] == "done"
    assert prog["steps"][3]["status"] == "in_progress"
    assert prog["steps"][4]["status"] == "pending"

    dce_downloader._set_progress(10001066463, "form_submit", "blocked", "HTTP 433")
    blocked_prog = dce_downloader.get_download_progress(10001066463)
    assert blocked_prog["status"] == "blocked"
    assert blocked_prog["steps"][4]["status"] == "failed"
    assert blocked_prog["error_message"] == "HTTP 433"
