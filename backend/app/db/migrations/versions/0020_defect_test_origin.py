"""Persist defect_test_origin (GENERATED or USER) on g2_defects and failure_analyses.

Revision ID: 0020_defect_test_origin
Revises: 0019_webhook_secrets_body_sha
Create Date: 2026-12-14 14:35:00.000000
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "0020_defect_test_origin"
down_revision: Union[str, None] = "0019_webhook_secrets_body_sha"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "g2_defects",
        sa.Column("defect_test_origin", sa.String(length=20), nullable=False, server_default="USER"),
    )
    op.add_column(
        "failure_analyses",
        sa.Column("defect_test_origin", sa.String(length=20), nullable=False, server_default="USER"),
    )


def downgrade() -> None:
    op.drop_column("failure_analyses", "defect_test_origin")
    op.drop_column("g2_defects", "defect_test_origin")
