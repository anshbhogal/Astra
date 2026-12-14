"""Add encrypted per-project webhook secret and persisted webhook body_sha256.

Revision ID: 0019_webhook_secrets_body_sha
Revises: 0018_soft_deletes
Create Date: 2026-12-14 13:00:00.000000
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "0019_webhook_secrets_body_sha"
down_revision: Union[str, None] = "0018_soft_deletes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "projects",
        sa.Column("webhook_secret_encrypted", sa.Text(), nullable=True),
    )
    op.add_column(
        "webhook_events",
        sa.Column("body_sha256", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_webhook_events_body_sha256",
        "webhook_events",
        ["body_sha256"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_webhook_events_body_sha256", table_name="webhook_events")
    op.drop_column("webhook_events", "body_sha256")
    op.drop_column("projects", "webhook_secret_encrypted")
