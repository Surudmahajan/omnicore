"""Widen integrity_hash columns from VARCHAR(64) to VARCHAR(128) for 'sha256:' prefix

Revision ID: 0003_widen_integrity_hash
Revises: 0002_phase3_schema
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "0003_widen_integrity_hash"
down_revision: Union[str, None] = "0002_phase3_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("datasets", "dataset_versions", "custom_datasets")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    for table in _TABLES:
        if table not in tables:
            continue
        cols = {c["name"]: c for c in inspector.get_columns(table)}
        col = cols.get("integrity_hash")
        if not col:
            continue
        cur_len = getattr(col.get("type"), "length", None)
        if cur_len is None or cur_len < 128:
            with op.batch_alter_table(table) as batch_op:
                batch_op.alter_column(
                    "integrity_hash",
                    existing_type=sa.String(cur_len or 64),
                    type_=sa.String(128),
                    existing_nullable=True,
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    for table in _TABLES:
        if table not in tables:
            continue
        cols = {c["name"]: c for c in inspector.get_columns(table)}
        if "integrity_hash" in cols:
            with op.batch_alter_table(table) as batch_op:
                batch_op.alter_column(
                    "integrity_hash",
                    existing_type=sa.String(128),
                    type_=sa.String(64),
                    existing_nullable=True,
                )
