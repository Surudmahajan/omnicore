"""Phase 1 & Phase 2 baseline idempotent schema migration

Revision ID: 0001_phase1_phase2
Revises:
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "0001_phase1_phase2"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _add_column_if_missing(inspector, table_name: str, col: sa.Column) -> None:
    existing = {c["name"] for c in inspector.get_columns(table_name)}
    if col.name not in existing:
        with op.batch_alter_table(table_name) as batch_op:
            batch_op.add_column(col)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    # Brand new database: create full current schema directly from ORM metadata.
    if "users" not in tables:
        from database import Base
        import models  # noqa: F401
        Base.metadata.create_all(bind=bind)
        return

    # Existing legacy database (e.g. Neon from main): add Phase 1 + Phase 2 columns safely.
    _add_column_if_missing(inspector, "users", sa.Column("role", sa.String(20), nullable=False, server_default="user"))
    _add_column_if_missing(inspector, "users", sa.Column("token_version", sa.Integer(), nullable=False, server_default="1"))
    _add_column_if_missing(inspector, "users", sa.Column("failed_login_count", sa.Integer(), nullable=False, server_default="0"))
    _add_column_if_missing(inspector, "users", sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))

    if "refresh_tokens" in tables:
        _add_column_if_missing(inspector, "refresh_tokens", sa.Column("family_id", sa.String(36), nullable=True))

    if "api_keys" in tables:
        _add_column_if_missing(inspector, "api_keys", sa.Column("scopes", sa.Text(), nullable=False, server_default='["read:datasets"]'))
        _add_column_if_missing(inspector, "api_keys", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))

    if "datasets" in tables:
        _add_column_if_missing(inspector, "datasets", sa.Column("mirror_backends", sa.Text(), nullable=True))
        _add_column_if_missing(inspector, "datasets", sa.Column("mirror_synced_at", sa.DateTime(timezone=True), nullable=True))

    if "usage_stats" in tables:
        _add_column_if_missing(inspector, "usage_stats", sa.Column("dataset_id", sa.String(36), nullable=True))

    if "audit_events" not in tables:
        op.create_table(
            "audit_events",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("actor_id", sa.String(36), nullable=True),
            sa.Column("actor_ip", sa.String(64), nullable=True),
            sa.Column("action", sa.String(100), nullable=False),
            sa.Column("target_type", sa.String(50), nullable=True),
            sa.Column("target_id", sa.String(100), nullable=True),
            sa.Column("detail", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_audit_events_actor_id", "audit_events", ["actor_id"])
        op.create_index("ix_audit_events_action", "audit_events", ["action"])
        op.create_index("ix_audit_events_created_at", "audit_events", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    if "audit_events" in tables:
        op.drop_table("audit_events")

    if "datasets" in tables:
        existing = {c["name"] for c in inspector.get_columns("datasets")}
        with op.batch_alter_table("datasets") as batch_op:
            if "mirror_synced_at" in existing:
                batch_op.drop_column("mirror_synced_at")
            if "mirror_backends" in existing:
                batch_op.drop_column("mirror_backends")
