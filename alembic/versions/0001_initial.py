"""initial multitenant schema

Revision ID: 0001
Revises:
Create Date: 2026-05-27

Three tables: user_links (the link Telegram chat <-> A2A user), link_tokens
(short-lived enrollment tokens), sessions (persistent A2A contextId cache).
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_links",
        sa.Column("a2a_user_id", sa.String(255), nullable=False),
        sa.Column("channel", sa.String(64), nullable=False),
        sa.Column("channel_chat_id", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=True),
        sa.Column("linked_at", sa.DateTime, nullable=False),
        sa.PrimaryKeyConstraint("a2a_user_id", "channel", name="user_links_pk"),
        sa.UniqueConstraint(
            "channel", "channel_chat_id", name="user_links_chat_unique"
        ),
    )
    op.create_table(
        "link_tokens",
        sa.Column("token", sa.String(128), primary_key=True),
        sa.Column("a2a_user_id", sa.String(255), nullable=False),
        sa.Column("channel", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
        sa.Column("consumed_at", sa.DateTime, nullable=True),
    )
    op.create_index("link_tokens_expires_idx", "link_tokens", ["expires_at"])
    op.create_table(
        "sessions",
        sa.Column("session_key", sa.String(512), primary_key=True),
        sa.Column("context_id", sa.String(255), nullable=True),
        sa.Column("last_activity", sa.DateTime, nullable=False),
    )
    op.create_index("sessions_last_activity_idx", "sessions", ["last_activity"])


def downgrade() -> None:
    op.drop_index("sessions_last_activity_idx", table_name="sessions")
    op.drop_table("sessions")
    op.drop_index("link_tokens_expires_idx", table_name="link_tokens")
    op.drop_table("link_tokens")
    op.drop_table("user_links")
