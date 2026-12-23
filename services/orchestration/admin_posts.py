"""The administrator channel post of a tenant's record, kept in the platform-owned admin_posts.

A limit grant request and a model path episode each post once to the administrators. The post's
channel, timestamp, owner token, and blocks are stored apart from the tenant's record, so only a
platform role writes them and a tenant role reads only its own.
"""

from __future__ import annotations

from typing import Any

from database.models.schema import admin_posts
from sqlalchemy import Table, and_, func
from sqlalchemy.dialects.postgresql import insert

LIMIT_GRANT_POST = "limit_grant"
MODEL_PATH_POST = "model_path"


def admin_post_columns() -> tuple[Any, ...]:
    """The admin post's columns, named as the record's admin_slack_* fields."""
    return (
        admin_posts.c.slack_channel.label("admin_slack_channel"),
        admin_posts.c.slack_ts.label("admin_slack_ts"),
        admin_posts.c.slack_token.label("admin_slack_token"),
        admin_posts.c.slack_blocks.label("admin_slack_blocks"),
    )


def with_admin_post(table: Table, kind: str, subject: Any) -> Any:
    """Join ``table`` to the admin post of each of its rows, or to none when it has not posted."""
    return table.outerjoin(
        admin_posts,
        and_(
            admin_posts.c.tenant == table.c.tenant,
            admin_posts.c.subject_kind == kind,
            admin_posts.c.subject_id == subject,
        ),
    )


def admin_post_upsert(
    *, tenant: str, kind: str, subject: str, channel: str, ts: str, token: str, blocks: str
) -> Any:
    values = {
        "slack_channel": channel,
        "slack_ts": ts,
        "slack_token": token,
        "slack_blocks": blocks,
    }
    return (
        insert(admin_posts)
        .values(tenant=tenant, subject_kind=kind, subject_id=subject, **values)
        .on_conflict_do_update(
            index_elements=[
                admin_posts.c.tenant,
                admin_posts.c.subject_kind,
                admin_posts.c.subject_id,
            ],
            set_={**values, "updated_at": func.now()},
        )
    )
