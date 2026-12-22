"""Remove the retired migration-only operational-record archive.

Revision ID: c01f9f74b210
Revises: f02a78370212
"""
from typing import Sequence, Union

from alembic import op


revision: str = "c01f9f74b210"
down_revision: Union[str, Sequence[str], None] = "f02a78370212"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS legacy_operational_records")


def downgrade() -> None:
    # This retired source-format table is deliberately not recreated.
    pass
