# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/alembic/versions/12555df21140_add_ab_testing_variants_to_servers.py
Copyright 2026
SPDX-License-Identifier: Apache-2.0

Add server_variants and variant association tables for A/B testing

Revision ID: 12555df21140
Revises: e198602c3c1e
Create Date: 2025-07-01 00:00:00.000000
"""

# Third-Party
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "12555df21140"
down_revision = "e198602c3c1e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add server_variants table and variant association tables, plus variant_id on server_metrics."""
    inspector = sa.inspect(op.get_bind())
    existing_tables = inspector.get_table_names()

    # Create server_variants table if absent (fresh DBs create it via db.py models)
    if "server_variants" not in existing_tables:
        op.create_table(
            "server_variants",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("server_id", sa.String(36), sa.ForeignKey("servers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("weight", sa.Integer(), nullable=False, server_default="50"),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="true"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("server_id", "name", name="uq_server_variant_name"),
            sa.CheckConstraint("weight >= 1 AND weight <= 100", name="ck_variant_weight_range"),
        )
        op.create_index("ix_server_variants_server_id", "server_variants", ["server_id"])

    if "variant_tool_association" not in existing_tables:
        op.create_table(
            "variant_tool_association",
            sa.Column("variant_id", sa.String(36), sa.ForeignKey("server_variants.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("tool_id", sa.String(36), sa.ForeignKey("tools.id", ondelete="CASCADE"), primary_key=True),
        )

    if "variant_resource_association" not in existing_tables:
        op.create_table(
            "variant_resource_association",
            sa.Column("variant_id", sa.String(36), sa.ForeignKey("server_variants.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("resource_id", sa.String(36), sa.ForeignKey("resources.id", ondelete="CASCADE"), primary_key=True),
        )

    if "variant_prompt_association" not in existing_tables:
        op.create_table(
            "variant_prompt_association",
            sa.Column("variant_id", sa.String(36), sa.ForeignKey("server_variants.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("prompt_id", sa.String(36), sa.ForeignKey("prompts.id", ondelete="CASCADE"), primary_key=True),
        )

    # Add variant_id column to server_metrics for A/B attribution
    # Note: ForeignKey is intentionally omitted — SQLite does not support adding FK
    # constraints via ALTER TABLE. The ORM relationship handles this at the model level;
    # fresh databases get the FK via db.py create_all().
    if "server_metrics" in existing_tables:
        columns = [col["name"] for col in inspector.get_columns("server_metrics")]
        if "variant_id" not in columns:
            op.add_column(
                "server_metrics",
                sa.Column("variant_id", sa.String(36), nullable=True),
            )
            op.create_index("ix_server_metrics_variant_id", "server_metrics", ["variant_id"])


def downgrade() -> None:
    """Remove server_variants tables and variant_id column from server_metrics."""
    inspector = sa.inspect(op.get_bind())
    existing_tables = inspector.get_table_names()

    if "server_metrics" in existing_tables:
        columns = [col["name"] for col in inspector.get_columns("server_metrics")]
        if "variant_id" in columns:
            op.drop_index("ix_server_metrics_variant_id", table_name="server_metrics")
            op.drop_column("server_metrics", "variant_id")

    for tbl in ("variant_prompt_association", "variant_resource_association", "variant_tool_association"):
        if tbl in existing_tables:
            op.drop_table(tbl)

    if "server_variants" in existing_tables:
        op.drop_index("ix_server_variants_server_id", table_name="server_variants")
        op.drop_table("server_variants")
