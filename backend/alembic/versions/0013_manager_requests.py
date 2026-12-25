"""Requests for a human, delivered to the managers' WhatsApp group

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-25

The managers do not sit in the panel, so `chats.needs_attention` reaches
nobody. That flag also cannot drive a notification: it is raised once and
stays up until a manager answers, so a second question from the same
customer changes nothing about it.

`manager_requests` is one row per customer message that needs a person.
The UNIQUE constraint is the dedup (invariant 2): a retried pipeline pass
cannot announce the same message twice.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "manager_requests",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("trigger_message_id", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column(
            "not_before",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("outbound_message_id", sa.Uuid(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("handled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_manager_requests")),
        sa.ForeignKeyConstraint(
            ["chat_id"],
            ["chats.id"],
            name=op.f("fk_manager_requests_chat_id_chats"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "chat_id", "trigger_message_id", "reason", name="uq_manager_requests_trigger"
        ),
    )
    op.create_index(
        "ix_manager_requests_open",
        "manager_requests",
        ["status", "not_before"],
        postgresql_where=sa.text("status IN ('pending', 'queued')"),
    )
    op.create_index("ix_manager_requests_chat", "manager_requests", ["chat_id", "handled_at"])


def downgrade() -> None:
    op.drop_index("ix_manager_requests_chat", table_name="manager_requests")
    op.drop_index("ix_manager_requests_open", table_name="manager_requests")
    op.drop_table("manager_requests")
