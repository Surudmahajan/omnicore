"""
OmniCore — Configuration
All settings are loaded from environment variables.
Never hardcode secrets, API keys, or deployment URLs.
"""
from typing import Optional
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_JWT_SECRET = "change-me-in-production-minimum-256-bit-random-secret"


class Settings(BaseSettings):
    # ── Application ──────────────────────────────────────────────────────────
    APP_NAME: str = "OmniCore"
    APP_VERSION: str = "1.0.0"
    ENVIRONMENT: str = "development"
    DEBUG: bool = False
    PUBLIC_BASE_URL: str = "https://omnicoreapi.onrender.com"
    DISABLE_DOCS_IN_PROD: bool = True
    DISABLE_SCHEDULER: bool = False

    # ── Security & JWT ────────────────────────────────────────────────────────
    JWT_SECRET: str = DEFAULT_JWT_SECRET
    JWT_ALGORITHM: str = "HS256"
    JWT_ISSUER: str = "omnicore"
    JWT_AUDIENCE: str = "omnicore-api"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    MAX_BODY_SIZE_BYTES: int = 1_048_576  # 1 MB
    TRUSTED_PROXIES: str = "127.0.0.1"

    # ── Database ──────────────────────────────────────────────────────────────
    DATABASE_PATH: str = "./data/database/omnicore.db"
    # Set DATABASE_URL to override SQLite (e.g. postgresql://user:pass@host/db)
    DATABASE_URL: Optional[str] = None
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_RECYCLE: int = 300

    # ── Dataset Storage & Cache ───────────────────────────────────────────────
    DATASET_STORAGE_PATH: str = "./data/cache"
    CACHE_MAX_BYTES: int = 524_288_000  # 500 MB

    # ── AI Providers — Multi-Key Rotation & Failover (OpenRouter + NVIDIA NIM)
    AI_PROVIDER_ORDER: str = "openrouter,nvidia"
    OPENROUTER_API_KEY: Optional[str] = None
    OPENROUTER_API_KEYS: Optional[str] = None   # Comma-separated key rotation pool
    OPENROUTER_MODEL: str = "meta-llama/llama-3.3-70b-instruct"
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"

    NVIDIA_API_KEY: Optional[str] = None
    NVIDIA_API_KEYS: Optional[str] = None       # Comma-separated key rotation pool
    NVIDIA_MODEL: str = "meta/llama-3.3-70b-instruct"
    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    AI_COOLDOWN_SECONDS: int = 300

    # ── URL-to-API Extractor & Desktop App Mode ──────────────────────────────
    DESKTOP_MODE: bool = False
    DESKTOP_REMOTE_API_URL: Optional[str] = None
    EXTRACTOR_MAX_BYTES: int = 3_145_728        # 3 MB max fetch size
    EXTRACTOR_TIMEOUT_SECONDS: float = 12.0
    FREE_CUSTOM_API_LIMIT: int = 3
    FREE_MONTHLY_API_CALLS: int = 10_000
    FREE_DAILY_BUILDPILOT_CALLS: int = 15
    ADMIN_EMAILS: str = ""                      # Optional comma-separated bootstrap admin emails

    # ── Billing & Subscriptions (Razorpay / Stripe) ──────────────────────────
    BILLING_PROVIDER: str = "razorpay"          # "razorpay" or "stripe"
    STRIPE_SECRET_KEY: Optional[str] = None
    STRIPE_WEBHOOK_SECRET: Optional[str] = None
    STRIPE_PRICE_PRO: Optional[str] = None
    STRIPE_PRICE_ENTERPRISE: Optional[str] = None
    RAZORPAY_KEY_ID: Optional[str] = None
    RAZORPAY_KEY_SECRET: Optional[str] = None
    RAZORPAY_WEBHOOK_SECRET: Optional[str] = None
    RAZORPAY_PLAN_PRO: Optional[str] = None
    RAZORPAY_PLAN_ENTERPRISE: Optional[str] = None

    # ── CORS ──────────────────────────────────────────────────────────────────
    FRONTEND_URL: str = "http://localhost:3000"
    # Comma-separated list of allowed origins
    ALLOWED_ORIGINS: str = "http://localhost:3000"

    # ── Firebase Server-Side Auth (Shared Univo Identity) ─────────────────────
    FIREBASE_PROJECT_ID: Optional[str] = None
    FIREBASE_CLIENT_EMAIL: Optional[str] = None
    FIREBASE_PRIVATE_KEY: Optional[str] = None
    FIREBASE_WEB_API_KEY: Optional[str] = None
    FIREBASE_WEB_AUTH_DOMAIN: Optional[str] = None
    FIREBASE_WEB_APP_ID: Optional[str] = None
    UNIVO_APP_URL: str = "http://localhost:5173"

    # ── Rate Limiting ─────────────────────────────────────────────────────────
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_AUTH: str = "5 per 15 minutes"
    RATE_LIMIT_API: str = "200/minute"
    RATE_LIMIT_BUILDPILOT: str = "20/minute"
    RATE_LIMIT_CONSOLE: str = "30/minute"
    RATE_LIMIT_EXTRACTOR: str = "10/minute"
    RATE_LIMIT_MCP: str = "120/minute"

    # ── Sync Engine ───────────────────────────────────────────────────────────
    SYNC_INTERVAL_HOURS: int = 24
    SYNC_STARTUP_DELAY_SECONDS: int = 60
    SYNC_MAX_PER_CYCLE: int = 5

    # ── 2-Way Cloud Storage (Primary + Failover) ─────────────────────────────
    STORAGE_PRIMARY: str = "hf"            # "hf" or "s3"
    STORAGE_SECONDARY: str = "s3"          # "s3", "hf", or "none"

    # ── HuggingFace Registry & Deployment ────────────────────────────────────
    HF_TOKEN: Optional[str] = None
    HF_ORG_NAME: str = "omnicore-data"
    HF_SPACE_URL: Optional[str] = None

    # ── S3-Compatible Failover Storage (Backblaze B2 / Cloudflare R2 / MinIO) ─
    S3_ENDPOINT_URL: Optional[str] = None
    S3_REGION: str = "us-east-1"
    S3_BUCKET: Optional[str] = None
    S3_ACCESS_KEY_ID: Optional[str] = None
    S3_SECRET_ACCESS_KEY: Optional[str] = None
    S3_PREFIX: str = "omnicore-registry"

    # ── Validation ────────────────────────────────────────────────────────────
    @model_validator(mode="after")
    def validate_production_security(self):
        if self.ENVIRONMENT.lower() == "production":
            if (
                not self.JWT_SECRET
                or self.JWT_SECRET == DEFAULT_JWT_SECRET
                or self.JWT_SECRET.startswith("change-me")
                or len(self.JWT_SECRET) < 32
            ):
                raise ValueError(
                    "JWT_SECRET must be set to a strong secret (>= 32 chars) in production."
                )
        return self

    # ── Properties ───────────────────────────────────────────────────────────
    @property
    def database_url(self) -> str:
        if self.DATABASE_URL:
            return self.DATABASE_URL
        return f"sqlite:///{self.DATABASE_PATH}"

    @property
    def allowed_origins_list(self) -> list[str]:
        origins = [o.strip() for o in self.ALLOWED_ORIGINS.split(",") if o.strip()]
        if self.FRONTEND_URL and self.FRONTEND_URL not in origins:
            origins.append(self.FRONTEND_URL)
        return origins

    @property
    def trusted_proxies_list(self) -> list[str]:
        return [p.strip() for p in self.TRUSTED_PROXIES.split(",") if p.strip()]

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.lower() == "production"

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
    )


settings = Settings()
