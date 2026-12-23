"""tenant_bundle_activations table holding each tenant's last activated config bundle

Revision ID: 0027_tenant_bundle_activation
Revises: 0026_parked_run_cap
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027_tenant_bundle_activation"
down_revision: str | None = "0026_parked_run_cap"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "agent_platform"
TABLE = "tenant_bundle_activations"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant", sa.String(32), primary_key=True),
        sa.Column("bundle", sa.JSON(), nullable=False),
        sa.Column("escalation", sa.JSON(), nullable=True),
        sa.Column(
            "activated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table(TABLE, schema=SCHEMA)
