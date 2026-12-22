"""Centralized configurable defaults & runtime capability checks for Moustashar AI agents."""

from __future__ import annotations

from decimal import Decimal
from typing import Dict

AGENT_CREDIT_COSTS: Dict[str, int] = {
    "requirements_matrix": 3,
    "ingest_supplier_quote": 2,
    "price_whatif": 0,
    "check_ceiling": 0,
}

# Statutory Moroccan Decree 2-22-431 Art. 91 cap & default tax/margin fallbacks
ART91_DEFAULT_CEILING_TTC = Decimal("500000.00")
DEFAULT_MARGIN_PCT = 25.0
DEFAULT_TVA_RATE = 20.0


def is_mailer_configured() -> bool:
    """Detect dynamically whether real SMTP credentials are configured."""
    try:
        from src.config import settings

        host = str(getattr(settings, "smtp_host", "") or "").strip()
        user = str(getattr(settings, "smtp_user", "") or "").strip()
        pwd = str(getattr(settings, "smtp_password", "") or "").strip()
        return bool(host and user and pwd)
    except Exception:
        return False
