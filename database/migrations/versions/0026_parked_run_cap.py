"""parked_run_caps table holding each tenant whose parked runs reach MAX_PARKED_RUNS

Revision ID: 0026_parked_run_cap
Revises: 0025_claim_repo
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026_parked_run_cap"
down_revision: str | None = "0025_claim_repo"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "agent_platform"
TABLE = "parked_run_caps"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant", sa.String(32), primary_key=True),
        sa.Column("episode", sa.String(32), nullable=False),
        sa.Column(
            "reached_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table(TABLE, schema=SCHEMA)
