"""tenant_disables table for the platform disable that holds a tenant's schedules paused

Revision ID: 0028_tenant_disable
Revises: 0027_tenant_bundle_activation
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0028_tenant_disable"
down_revision: str | None = "0027_tenant_bundle_activation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "agent_platform"
TABLE = "tenant_disables"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant", sa.String(32), primary_key=True),
        sa.Column("disabled_by", sa.String(128), nullable=False),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=False),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table(TABLE, schema=SCHEMA)
