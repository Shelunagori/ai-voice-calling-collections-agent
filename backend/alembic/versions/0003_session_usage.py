"""per-call usage on voice_sessions

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-29

Adds voice_sessions.usage (JSON): metered STT seconds, TTS characters, LLM requests and,
once Twilio reports it, telephony seconds. Existing rows keep NULL (never metered).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("voice_sessions", schema=None) as batch_op:
        batch_op.add_column(sa.Column("usage", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("voice_sessions", schema=None) as batch_op:
        batch_op.drop_column("usage")
