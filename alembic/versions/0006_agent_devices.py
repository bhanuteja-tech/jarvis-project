"""create registered desktop agent devices

Revision ID: 0006
Revises: 0005

Ported cleanly from origin/fix/computer-confirmation-fail-closed with FK ownership
aligned to master's multi-tenant ``users.id`` (UUID, ON DELETE CASCADE).
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_devices",
        sa.Column("id", sa.Uuid(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_agent_devices_token_hash"),
    )
    op.create_index("ix_agent_devices_user_id", "agent_devices", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_devices_user_id", table_name="agent_devices")
    op.drop_table("agent_devices")
