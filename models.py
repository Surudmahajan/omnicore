"""
OmniCore — Database Models
All SQLAlchemy ORM models.
Schema is SQLite-first but PostgreSQL-compatible.
"""
import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger, Boolean, Column, DateTime, Float, ForeignKey,
    Index, Integer, String, Text, UniqueConstraint, text,
)
from sqlalchemy.orm import relationship

from database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.isoformat() + "Z"
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ── Users ─────────────────────────────────────────────────────────────────────

class User(Base):
    __tablename__ = "users"

    id = Column(String(36), primary_key=True, default=_uuid)
    email = Column(String(255), unique=True, nullable=False, index=True)
    username = Column(String(100), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    firebase_uid = Column(String(128), unique=True, nullable=True, index=True)
    auth_provider = Column(String(32), default="local", nullable=False)
    role = Column(String(20), default="user", nullable=False, index=True)
    plan_tier = Column(String(30), default="free", nullable=False)       # free / pro / enterprise / exempt
    is_test_user = Column(Boolean, default=False, nullable=False)        # strictly 1 allowed via partial unique index
    is_active = Column(Boolean, default=True, nullable=False)
    is_verified = Column(Boolean, default=False, nullable=False)
    token_version = Column(Integer, default=0, nullable=False)
    failed_login_count = Column(Integer, default=0, nullable=False)
    locked_until = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    last_login = Column(DateTime(timezone=True), nullable=True)

    api_keys = relationship("APIKey", back_populates="user", cascade="all, delete-orphan")
    saved_datasets = relationship("SavedDataset", back_populates="user", cascade="all, delete-orphan")
    usage_stats = relationship("UsageStat", back_populates="user", cascade="all, delete-orphan")
    search_history = relationship("SearchHistory", back_populates="user", cascade="all, delete-orphan")
    refresh_tokens = relationship("RefreshToken", back_populates="user", cascade="all, delete-orphan")
    custom_datasets = relationship("CustomDataset", back_populates="user", cascade="all, delete-orphan")
    usage_counters = relationship("UsageCounter", back_populates="user", cascade="all, delete-orphan")
    subscription = relationship("Subscription", back_populates="user", uselist=False, cascade="all, delete-orphan")

    __table_args__ = (
        Index(
            "ix_users_single_test_user",
            "is_test_user",
            unique=True,
            sqlite_where=text("is_test_user = 1"),
            postgresql_where=text("is_test_user IS TRUE"),
        ),
    )

    @property
    def is_subscription_exempt(self) -> bool:
        return bool(
            self.is_test_user
            or self.role == "admin"
            or (self.plan_tier or "").lower() in ("pro", "enterprise", "exempt")
        )


# ── Refresh Tokens ────────────────────────────────────────────────────────────

class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    family_id = Column(String(36), nullable=False, index=True, default=_uuid)
    token_hash = Column(String(64), unique=True, nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    revoked = Column(Boolean, default=False, nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", back_populates="refresh_tokens")


# ── API Keys ──────────────────────────────────────────────────────────────────

class APIKey(Base):
    __tablename__ = "api_keys"

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    key_hash = Column(String(64), unique=True, nullable=False)
    key_prefix = Column(String(16), nullable=False)   # First 12 chars — shown in UI
    name = Column(String(100), nullable=False, default="Default Key")
    scopes = Column(Text, nullable=False, default='["datasets:read"]')
    is_active = Column(Boolean, default=True, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    last_used = Column(DateTime(timezone=True), nullable=True)
    usage_count = Column(Integer, default=0, nullable=False)

    user = relationship("User", back_populates="api_keys")
    usage_stats = relationship("UsageStat", back_populates="api_key", cascade="all, delete-orphan")

    @property
    def scopes_list(self) -> list[str]:
        try:
            return json.loads(self.scopes) if self.scopes else ["datasets:read"]
        except Exception:
            return ["datasets:read"]


# ── Datasets ──────────────────────────────────────────────────────────────────

class Dataset(Base):
    __tablename__ = "datasets"

    id = Column(String(36), primary_key=True, default=_uuid)
    slug = Column(String(200), unique=True, nullable=False, index=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=False)

    # Classification
    domain = Column(String(100), nullable=False, index=True)     # IT, Electronics, Healthcare, Geography, Sports
    category = Column(String(100), nullable=False)
    tags = Column(Text, nullable=False, default="[]")             # JSON array of strings
    solution_packs = Column(Text, nullable=False, default="[]")   # JSON array of pack names

    # Provenance (immutable after creation)
    source = Column(String(200), nullable=False)
    source_url = Column(String(500), nullable=False)
    connector = Column(String(100), nullable=False)
    license = Column(String(100), nullable=False)
    downloaded_date = Column(DateTime(timezone=True), nullable=True)

    # Versioning & Sync
    version = Column(String(20), nullable=False, default="1.0.0")
    last_sync = Column(DateTime(timezone=True), nullable=True)
    next_sync = Column(DateTime(timezone=True), nullable=True)
    sync_frequency = Column(String(20), nullable=False, default="weekly")  # daily/weekly/monthly/manual

    # Data characteristics
    record_count = Column(Integer, nullable=True)
    columns_count = Column(Integer, nullable=True)
    file_size_bytes = Column(BigInteger, nullable=True)
    file_format = Column(String(20), nullable=False, default="parquet")
    schema_info = Column(Text, nullable=True)     # JSON: {fields: [{name, type, description}]}
    statistics = Column(Text, nullable=True)      # JSON: {min, max, mean, null_pct, etc.}

    # Quality & Integrity
    quality_score = Column(Float, nullable=False, default=0.0)    # 0.0–10.0
    integrity_hash = Column(String(128), nullable=True)             # SHA-256 of dataset file
    processing_status = Column(String(50), nullable=False, default="ready")
    mirror_backends = Column(Text, nullable=True)                  # JSON dict of mirror status per backend
    mirror_synced_at = Column(DateTime(timezone=True), nullable=True)

    # Discovery
    popularity = Column(Integer, default=0, nullable=False)
    endpoint = Column(String(200), nullable=False)

    # Meta
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    versions = relationship("DatasetVersion", back_populates="dataset", cascade="all, delete-orphan")
    sync_logs = relationship("SyncLog", back_populates="dataset", cascade="all, delete-orphan")
    saved_by = relationship("SavedDataset", back_populates="dataset", cascade="all, delete-orphan")

    # ── Convenience helpers ──────────────────────────────────────────────────
    @property
    def tags_list(self) -> list:
        return json.loads(self.tags) if self.tags else []

    @property
    def solution_packs_list(self) -> list:
        return json.loads(self.solution_packs) if self.solution_packs else []

    @property
    def schema_dict(self) -> dict:
        return json.loads(self.schema_info) if self.schema_info else {}

    @property
    def statistics_dict(self) -> dict:
        return json.loads(self.statistics) if self.statistics else {}

    @property
    def mirror_backends_dict(self) -> dict:
        return json.loads(self.mirror_backends) if self.mirror_backends else {}

    def to_dict(self, include_provenance: bool = True) -> dict:
        d = {
            "id": self.id,
            "slug": self.slug,
            "name": self.name,
            "description": self.description,
            "domain": self.domain,
            "category": self.category,
            "tags": self.tags_list,
            "solution_packs": self.solution_packs_list,
            "endpoint": self.endpoint,
            "version": self.version,
            "record_count": self.record_count,
            "columns_count": self.columns_count,
            "file_size_bytes": self.file_size_bytes,
            "file_format": self.file_format,
            "quality_score": self.quality_score,
            "processing_status": self.processing_status,
            "popularity": self.popularity,
            "sync_frequency": self.sync_frequency,
            "last_sync": _iso_utc(self.last_sync),
            "next_sync": _iso_utc(self.next_sync),
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
        }
        if include_provenance:
            d["provenance"] = {
                "source": self.source,
                "source_url": self.source_url,
                "connector": self.connector,
                "license": self.license,
                "downloaded_date": _iso_utc(self.downloaded_date),
                "integrity_hash": self.integrity_hash,
                "storage_mirrors": self.mirror_backends_dict,
                "mirror_synced_at": _iso_utc(self.mirror_synced_at),
            }
            d["schema"] = self.schema_dict
            d["statistics"] = self.statistics_dict
        return d


# ── Dataset Versions ──────────────────────────────────────────────────────────

class DatasetVersion(Base):
    __tablename__ = "dataset_versions"

    id = Column(String(36), primary_key=True, default=_uuid)
    dataset_id = Column(String(36), ForeignKey("datasets.id"), nullable=False)
    version = Column(String(20), nullable=False)
    file_path = Column(String(500), nullable=True)
    record_count = Column(Integer, nullable=True)
    quality_score = Column(Float, nullable=True)
    integrity_hash = Column(String(128), nullable=True)
    changelog = Column(Text, nullable=True)
    is_current = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)

    dataset = relationship("Dataset", back_populates="versions")


# ── Sync Logs ─────────────────────────────────────────────────────────────────

class SyncLog(Base):
    __tablename__ = "sync_logs"

    id = Column(String(36), primary_key=True, default=_uuid)
    dataset_id = Column(String(36), ForeignKey("datasets.id"), nullable=False)
    started_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(20), nullable=False, default="running")  # running / success / failed
    records_before = Column(Integer, nullable=True)
    records_after = Column(Integer, nullable=True)
    error_message = Column(Text, nullable=True)

    dataset = relationship("Dataset", back_populates="sync_logs")


# ── Saved Datasets ────────────────────────────────────────────────────────────

class SavedDataset(Base):
    __tablename__ = "saved_datasets"

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=False)
    dataset_id = Column(String(36), ForeignKey("datasets.id"), nullable=False)
    saved_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)

    user = relationship("User", back_populates="saved_datasets")
    dataset = relationship("Dataset", back_populates="saved_by")


# ── Usage Stats ───────────────────────────────────────────────────────────────

class UsageStat(Base):
    __tablename__ = "usage_stats"

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=True, index=True)
    api_key_id = Column(String(36), ForeignKey("api_keys.id"), nullable=True)
    endpoint = Column(String(200), nullable=False)
    dataset_id = Column(String(36), ForeignKey("datasets.id"), nullable=True, index=True)
    response_time_ms = Column(Integer, nullable=True)
    status_code = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)

    user = relationship("User", back_populates="usage_stats")
    api_key = relationship("APIKey", back_populates="usage_stats")


# ── Search History ────────────────────────────────────────────────────────────

class SearchHistory(Base):
    __tablename__ = "search_history"

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=True)
    query = Column(String(500), nullable=False)
    results_count = Column(Integer, nullable=False, default=0)
    searched_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)

    user = relationship("User", back_populates="search_history")


# ── Audit Events (Append-Only Security Log) ───────────────────────────────────

class AuditEvent(Base):
    __tablename__ = "audit_events"

    id = Column(String(36), primary_key=True, default=_uuid)
    actor_id = Column(String(36), nullable=True, index=True)
    actor_ip = Column(String(64), nullable=True)
    action = Column(String(100), nullable=False, index=True)
    target_type = Column(String(50), nullable=True)
    target_id = Column(String(100), nullable=True)
    detail = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)


# ── Custom URL-to-API Datasets (Tenant-Isolated) ──────────────────────────────

class CustomDataset(Base):
    __tablename__ = "custom_datasets"

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    slug = Column(String(120), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    source_url = Column(String(1000), nullable=False)
    prompt = Column(Text, nullable=True)
    extract_mode = Column(String(40), nullable=False, default="auto")  # auto/json/table/rss_atom/json_ld/css_ai
    selector_spec = Column(Text, nullable=True)     # JSON CSS/field mapping rule
    schema_info = Column(Text, nullable=True)       # JSON inferred columns
    record_count = Column(Integer, nullable=False, default=0)
    file_size_bytes = Column(BigInteger, nullable=False, default=0)
    integrity_hash = Column(String(128), nullable=True)
    mirror_backends = Column(Text, nullable=True)   # JSON dict of 2-way storage status
    last_extracted_at = Column(DateTime(timezone=True), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    user = relationship("User", back_populates="custom_datasets")

    __table_args__ = (
        UniqueConstraint("user_id", "slug", name="uq_custom_datasets_user_slug"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "slug": self.slug,
            "name": self.name,
            "source_url": self.source_url,
            "prompt": self.prompt,
            "extract_mode": self.extract_mode,
            "selector_spec": json.loads(self.selector_spec) if self.selector_spec else None,
            "schema": json.loads(self.schema_info) if self.schema_info else {"fields": []},
            "record_count": self.record_count,
            "file_size_bytes": self.file_size_bytes,
            "integrity_hash": self.integrity_hash,
            "storage_mirrors": json.loads(self.mirror_backends) if self.mirror_backends else {},
            "endpoint": f"/api/v1/my-datasets/{self.slug}/data",
            "last_extracted_at": _iso_utc(self.last_extracted_at),
            "created_at": _iso_utc(self.created_at),
            "updated_at": _iso_utc(self.updated_at),
        }


# ── Update 2: Usage Counters & Subscriptions ─────────────────────────────────

class UsageCounter(Base):
    __tablename__ = "usage_counters"

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    metric = Column(String(40), nullable=False)       # api_calls / buildpilot_calls
    period_key = Column(String(16), nullable=False)   # YYYY-MM or YYYY-MM-DD
    count = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    user = relationship("User", back_populates="usage_counters")

    __table_args__ = (
        UniqueConstraint("user_id", "metric", "period_key", name="uq_usage_counters_user_metric_period"),
    )


class Subscription(Base):
    __tablename__ = "subscriptions"

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=False, unique=True, index=True)
    provider = Column(String(30), nullable=False, default="manual")
    external_customer_id = Column(String(120), nullable=True)
    external_subscription_id = Column(String(120), nullable=True, index=True)
    plan_tier = Column(String(30), nullable=False, default="free")
    status = Column(String(30), nullable=False, default="active")  # active / pending / past_due / cancelled / expired
    current_period_end = Column(DateTime(timezone=True), nullable=True)
    cancel_at_period_end = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    user = relationship("User", back_populates="subscription")


class BillingWebhookEvent(Base):
    __tablename__ = "billing_webhook_events"

    id = Column(String(36), primary_key=True, default=_uuid)
    provider = Column(String(30), nullable=False)
    event_id = Column(String(160), nullable=False, unique=True, index=True)
    event_type = Column(String(80), nullable=False)
    user_id = Column(String(36), nullable=True)
    status = Column(String(30), nullable=False, default="processed")
    processed_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
