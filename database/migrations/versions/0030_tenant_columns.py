"""tenant column on every tenant table, audit object locations, administrator posts, platform audit
events, tenant roles

Revision ID: 0030_tenant_columns
Revises: 0029_tenant_removed_state
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030_tenant_columns"
down_revision: str | None = "0029_tenant_removed_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "agent_platform"

INDEXED_TENANT_TABLES = ("task_snapshots", "audit_events", "suspended_flows", "usage_metrics")
REKEYED_TABLES = {"side_effects": "side_effect_key", "run_file_impact": "task_id"}
ADMIN_POST_COLUMNS = {
    "admin_slack_channel": sa.String(32),
    "admin_slack_ts": sa.String(32),
    "admin_slack_token": sa.String(64),
    "admin_slack_blocks": sa.Text(),
}
ADMIN_POST_TABLES = {
    "limit_grants": ("admin_slack_ts", "admin_slack_token", "admin_slack_blocks"),
    "model_path_health": tuple(ADMIN_POST_COLUMNS),
}


def _tenant() -> sa.Column:
    return sa.Column("tenant", sa.String(32), nullable=False)


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def _add_tenant(table: str) -> None:
    op.add_column(table, sa.Column("tenant", sa.String(32), nullable=True), schema=SCHEMA)
    execution = sa.table(
        "executions",
        sa.column("execution_id"),
        sa.column("workflow_id"),
        sa.column("tenant"),
        schema=SCHEMA,
    )
    key = "workflow_id" if table == "suspended_flows" else "execution_id"
    child = sa.table(table, sa.column(key), sa.column("tenant"), schema=SCHEMA)
    owner = (
        sa.select(sa.func.max(execution.c.tenant))
        .where(execution.c[key] == child.c[key])
        .scalar_subquery()
    )
    op.execute(sa.update(child).values(tenant=owner))
    _require_tenant(table)


def _require_tenant(table: str) -> None:
    rows = sa.table(table, sa.column("tenant"), schema=SCHEMA)
    op.execute(sa.update(rows).where(rows.c.tenant.is_(None)).values(tenant=""))
    op.alter_column(table, "tenant", existing_type=sa.String(32), nullable=False, schema=SCHEMA)


def _refuse_to_drop_audit_evidence() -> None:
    bind = op.get_bind()
    counts = {
        "platform_audit_events": bind.execute(
            sa.text("SELECT count(*) FROM agent_platform.platform_audit_events")
        ).scalar(),
        "audit_events.location": bind.execute(
            sa.text("SELECT count(*) FROM agent_platform.audit_events WHERE location IS NOT NULL")
        ).scalar(),
        "audit_events.tenant": bind.execute(
            sa.text("SELECT count(*) FROM agent_platform.audit_events WHERE tenant <> ''")
        ).scalar(),
    }
    held = [
        f"{name} ({count} {'row' if count == 1 else 'rows'})"
        for name, count in counts.items()
        if count
    ]
    if held:
        raise RuntimeError(
            f"This downgrade drops {', '.join(held)}. Audit events are append-only evidence, so "
            "this downgrade refuses to run."
        )


def _location() -> sa.Column:
    return sa.Column("location", sa.Text(), nullable=True)


def _audit_columns() -> list[sa.Column]:
    return [
        sa.Column("event_id", sa.String(255), primary_key=True),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("execution_id", sa.String(64), nullable=False),
        sa.Column("workflow_id", sa.String(255), nullable=True),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("stage", sa.String(64), nullable=True),
        sa.Column("actor_type", sa.String(32), nullable=True),
        sa.Column("actor_id", sa.String(128), nullable=True),
        sa.Column("prev_state", sa.String(64), nullable=True),
        sa.Column("new_state", sa.String(64), nullable=True),
        sa.Column("decision", sa.String(64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("remedy", sa.Text(), nullable=True),
        sa.Column("alert_channels", sa.JSON(), nullable=True),
        sa.Column("prompt_version", sa.String(64), nullable=True),
        sa.Column("model_id", sa.String(128), nullable=True),
        sa.Column("policy_version", sa.String(64), nullable=True),
        sa.Column("correlation_ids", sa.JSON(), nullable=True),
        sa.Column("artifact_hashes", sa.JSON(), nullable=True),
        _created_at(),
        _tenant(),
        _location(),
    ]


def upgrade() -> None:
    _require_tenant("executions")

    for table in INDEXED_TENANT_TABLES:
        _add_tenant(table)
        op.create_index(op.f(f"ix_{table}_tenant"), table, ["tenant"], schema=SCHEMA)
    op.add_column("audit_events", _location(), schema=SCHEMA)

    for table, key in REKEYED_TABLES.items():
        _add_tenant(table)
        op.drop_constraint(op.f(f"pk_{table}"), table, type_="primary", schema=SCHEMA)
        op.create_primary_key(op.f(f"pk_{table}"), table, ["tenant", key], schema=SCHEMA)

    for table, columns in ADMIN_POST_TABLES.items():
        for column in columns:
            op.drop_column(table, column, schema=SCHEMA)

    op.create_table(
        "admin_posts",
        _tenant(),
        sa.Column("subject_kind", sa.String(32), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("slack_channel", sa.String(32), nullable=False, server_default=""),
        sa.Column("slack_ts", sa.String(32), nullable=False, server_default=""),
        sa.Column("slack_token", sa.String(64), nullable=False, server_default=""),
        sa.Column("slack_blocks", sa.Text(), nullable=False, server_default=""),
        _created_at(),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("tenant", "subject_kind", "subject_id"),
        schema=SCHEMA,
    )

    op.create_table("platform_audit_events", *_audit_columns(), schema=SCHEMA)
    for column in ("task_id", "execution_id", "tenant"):
        op.create_index(
            op.f(f"ix_platform_audit_events_{column}"),
            "platform_audit_events",
            [column],
            schema=SCHEMA,
        )

    op.create_table(
        "tenant_db_roles",
        sa.Column("role_name", sa.String(63), primary_key=True),
        _tenant(),
        _created_at(),
        schema=SCHEMA,
    )
    op.create_index(op.f("ix_tenant_db_roles_tenant"), "tenant_db_roles", ["tenant"], schema=SCHEMA)


def downgrade() -> None:
    _refuse_to_drop_audit_evidence()
    op.drop_table("tenant_db_roles", schema=SCHEMA)
    op.drop_table("platform_audit_events", schema=SCHEMA)
    op.drop_table("admin_posts", schema=SCHEMA)

    for table, columns in ADMIN_POST_TABLES.items():
        for column in columns:
            op.add_column(
                table,
                sa.Column(column, ADMIN_POST_COLUMNS[column], nullable=False, server_default=""),
                schema=SCHEMA,
            )

    for table, key in REKEYED_TABLES.items():
        op.drop_constraint(op.f(f"pk_{table}"), table, type_="primary", schema=SCHEMA)
        op.drop_column(table, "tenant", schema=SCHEMA)
        op.create_primary_key(op.f(f"pk_{table}"), table, [key], schema=SCHEMA)

    op.drop_column("audit_events", "location", schema=SCHEMA)
    for table in INDEXED_TENANT_TABLES:
        op.drop_index(op.f(f"ix_{table}_tenant"), table_name=table, schema=SCHEMA)
        op.drop_column(table, "tenant", schema=SCHEMA)

    op.alter_column(
        "executions", "tenant", existing_type=sa.String(32), nullable=True, schema=SCHEMA
    )
