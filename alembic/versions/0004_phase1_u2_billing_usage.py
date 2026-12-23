"""Update 2 Phase 1 schema: usage_counters, subscriptions, and billing_webhook_events

Revision ID: 0004_phase1_u2_billing_usage
Revises: 0003_widen_integrity_hash
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "0004_phase1_u2_billing_usage"
down_revision: Union[str, None] = "0003_widen_integrity_hash"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    if "usage_counters" not in tables:
        op.create_table(
            "usage_counters",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("metric", sa.String(40), nullable=False),
            sa.Column("period_key", sa.String(16), nullable=False),
            sa.Column("count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("user_id", "metric", "period_key", name="uq_usage_counters_user_metric_period"),
        )
        op.create_index("ix_usage_counters_user_id", "usage_counters", ["user_id"])

    if "subscriptions" not in tables:
        op.create_table(
            "subscriptions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("provider", sa.String(30), nullable=False, server_default="manual"),
            sa.Column("external_customer_id", sa.String(120), nullable=True),
            sa.Column("external_subscription_id", sa.String(120), nullable=True),
            sa.Column("plan_tier", sa.String(30), nullable=False, server_default="free"),
            sa.Column("status", sa.String(30), nullable=False, server_default="active"),
            sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_subscriptions_user_id", "subscriptions", ["user_id"], unique=True)
        op.create_index("ix_subscriptions_external_subscription_id", "subscriptions", ["external_subscription_id"])

    if "billing_webhook_events" not in tables:
        op.create_table(
            "billing_webhook_events",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("provider", sa.String(30), nullable=False),
            sa.Column("event_id", sa.String(160), nullable=False),
            sa.Column("event_type", sa.String(80), nullable=False),
            sa.Column("user_id", sa.String(36), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="processed"),
            sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_billing_webhook_events_event_id", "billing_webhook_events", ["event_id"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    for tbl in ("billing_webhook_events", "subscriptions", "usage_counters"):
        if tbl in tables:
            op.drop_table(tbl)
