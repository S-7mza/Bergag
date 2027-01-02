from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field

class Settings(BaseSettings):
    # Database
    database_url: str = Field(
        default="postgresql+asyncpg://hamza:rootpassword@localhost:5433/marchespublics",
        alias="DATABASE_URL"
    )
    postgres_db: str = Field(default="marchespublics", alias="POSTGRES_DB")
    postgres_user: str = Field(default="hamza", alias="POSTGRES_USER")
    postgres_password: str = Field(default="rootpassword", alias="POSTGRES_PASSWORD")
    redis_url: str = Field(default="redis://localhost:6379/0", alias="REDIS_URL")
    enable_in_web_background_tasks: bool = Field(
        default=True,
        alias="ENABLE_IN_WEB_BACKGROUND_TASKS",
    )
    use_unified_arq_scheduler: bool = Field(
        default=True,
        alias="USE_UNIFIED_ARQ_SCHEDULER",
    )

    # Application Base URL (for deep-linking Fiche 60s from alerts)
    app_url: str = Field(default="https://mostachar.ma", alias="APP_URL")

    # Scraper
    scraper_rate_limit_seconds: float = Field(default=1.0, alias="SCRAPER_RATE_LIMIT_SECONDS")
    scraper_page_size: int = Field(default=50, alias="SCRAPER_PAGE_SIZE")
    proxy_url: str | None = Field(default=None, alias="PROXY_URL")
    dce_inbox_dir: str | None = Field(default=None, alias="DCE_INBOX_DIR")
    dce_max_upload_mb: int = Field(default=200, alias="DCE_MAX_UPLOAD_MB")

    # AI & LLM
    gemini_api_key: str | None = Field(default=None, alias="GEMINI_API_KEY")
    openai_api_key: str | None = Field(default=None, alias="OPENAI_API_KEY")

    # SMTP Alert & Transactional Email Settings (Brevo / Resend / Gmail)
    smtp_host: str = Field(default="smtp.gmail.com", alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_user: str | None = Field(default=None, alias="SMTP_USER")
    smtp_password: str | None = Field(default=None, alias="SMTP_PASSWORD") # SMTP Key or App Password
    smtp_from_email: str | None = Field(default=None, alias="SMTP_FROM_EMAIL")
    smtp_reply_to: str | None = Field(default=None, alias="SMTP_REPLY_TO")
    alert_recipient_email: str | None = Field(default=None, alias="ALERT_RECIPIENT_EMAIL")
    subscription_notice_email: str | None = Field(
        default="mostacharmp@gmail.com",
        alias="SUBSCRIPTION_NOTICE_EMAIL",
    )

    # Enterprise Alerting & Webhooks
    webhook_url: str | None = Field(default=None, alias="WEBHOOK_URL")
    alert_min_score: float = Field(default=70.0, alias="ALERT_MIN_SCORE")
    alert_enable_email: bool = Field(default=True, alias="ALERT_ENABLE_EMAIL")
    alert_enable_webhook: bool = Field(default=True, alias="ALERT_ENABLE_WEBHOOK")
    daily_digest_hour: int = Field(default=9, alias="DAILY_DIGEST_HOUR")
    daily_digest_minute: int = Field(default=0, alias="DAILY_DIGEST_MINUTE")
    daily_sync_hour: int = Field(default=8, alias="DAILY_SYNC_HOUR")
    daily_sync_minute: int = Field(default=10, alias="DAILY_SYNC_MINUTE")
    ao_sync_hour: int = Field(default=8, alias="AO_SYNC_HOUR")
    ao_sync_minute: int = Field(default=40, alias="AO_SYNC_MINUTE")
    digest_timezone: str = Field(default="Africa/Casablanca", alias="DIGEST_TIMEZONE")

    # Security & RBAC
    jwt_secret_key: str = Field(
        default="bergag-procurement-secret-key-morocco-2026",
        alias="JWT_SECRET_KEY"
    )
    token_validity_seconds: int = Field(default=86400 * 7, alias="TOKEN_VALIDITY_SECONDS")
    allow_anonymous_dev_admin: bool = Field(default=False, alias="ALLOW_ANONYMOUS_DEV_ADMIN")
    google_oauth_client_id: str | None = Field(default=None, alias="GOOGLE_OAUTH_CLIENT_ID")
    email_verification_grace_hours: int = Field(default=12, alias="EMAIL_VERIFICATION_GRACE_HOURS")

    # B2B SaaS Launch Period & Entitlements
    launch_free_until: str | None = Field(default=None, alias="LAUNCH_FREE_UNTIL")
    default_trial_days: int = Field(default=30, alias="DEFAULT_TRIAL_DAYS")
    launch_cohort_tag: str = Field(default="early_adopter_2026", alias="LAUNCH_COHORT_TAG")
    enforce_plan_quotas: bool = Field(default=False, alias="ENFORCE_PLAN_QUOTAS")

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

settings = Settings()
