"""Phase 3 schema: Admin plan/test-user constraint & Custom URL-to-API datasets

Revision ID: 0002_phase3_schema
Revises: 0001_phase1_phase2
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "0002_phase3_schema"
down_revision: Union[str, None] = "0001_phase1_phase2"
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

    if "users" in tables:
        _add_column_if_missing(inspector, "users", sa.Column("plan_tier", sa.String(30), nullable=False, server_default="free"))
        _add_column_if_missing(inspector, "users", sa.Column("is_test_user", sa.Boolean(), nullable=False, server_default=sa.false()))

        indexes = {ix["name"] for ix in inspector.get_indexes("users")}
        if "ix_users_single_test_user" not in indexes:
            dialect = bind.dialect.name
            if dialect == "sqlite":
                op.execute("CREATE UNIQUE INDEX ix_users_single_test_user ON users (is_test_user) WHERE is_test_user = 1")
            else:
                op.execute("CREATE UNIQUE INDEX ix_users_single_test_user ON users (is_test_user) WHERE is_test_user IS TRUE")

    if "custom_datasets" not in tables:
        op.create_table(
            "custom_datasets",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("slug", sa.String(120), nullable=False),
            sa.Column("name", sa.String(200), nullable=False),
            sa.Column("source_url", sa.String(1000), nullable=False),
            sa.Column("prompt", sa.Text(), nullable=True),
            sa.Column("extract_mode", sa.String(40), nullable=False, server_default="auto"),
            sa.Column("selector_spec", sa.Text(), nullable=True),
            sa.Column("schema_info", sa.Text(), nullable=True),
            sa.Column("record_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("file_size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("integrity_hash", sa.String(64), nullable=True),
            sa.Column("mirror_backends", sa.Text(), nullable=True),
            sa.Column("last_extracted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("user_id", "slug", name="uq_custom_datasets_user_slug"),
        )
        op.create_index("ix_custom_datasets_user_id", "custom_datasets", ["user_id"])
        op.create_index("ix_custom_datasets_slug", "custom_datasets", ["slug"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    if "custom_datasets" in tables:
        op.drop_table("custom_datasets")
    if "users" in tables:
        indexes = {ix["name"] for ix in inspector.get_indexes("users")}
        if "ix_users_single_test_user" in indexes:
            op.drop_index("ix_users_single_test_user", table_name="users")
