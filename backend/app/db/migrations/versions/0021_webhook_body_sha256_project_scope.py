"""Scope webhook body_sha256 deduplication index by project_id.

Revision ID: 0021_webhook_body_project_idx
Revises: 0020_defect_test_origin
Create Date: 2026-12-16 12:55:00.000000
"""

from typing import Sequence, Union
from alembic import op


revision: str = "0021_webhook_body_project_idx"
down_revision: Union[str, None] = "0020_defect_test_origin"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_webhook_events_provider_project_body_sha256",
        "webhook_events",
        ["provider", "project_id", "body_sha256"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_webhook_events_provider_project_body_sha256", table_name="webhook_events")
