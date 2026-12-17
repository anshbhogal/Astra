"""Persist generated_test_sha256 on test_suites for hash-based defect_test_origin attribution.

Revision ID: 0022_test_suite_generated_sha256
Revises: 0021_webhook_body_project_idx
Create Date: 2026-12-17 01:05:00.000000
"""

from typing import Sequence, Union
import sqlalchemy as sa
from alembic import op


revision: str = "0022_test_suite_generated_sha256"
down_revision: Union[str, None] = "0021_webhook_body_project_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "test_suites",
        sa.Column("generated_test_sha256", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("test_suites", "generated_test_sha256")
