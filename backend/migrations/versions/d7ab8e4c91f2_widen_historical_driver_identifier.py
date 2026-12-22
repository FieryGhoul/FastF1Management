"""Widen session-record driver identifiers for historical imports.

Revision ID: d7ab8e4c91f2
Revises: c01f9f74b210
"""
from typing import Sequence, Union

from alembic import op


revision: str = "d7ab8e4c91f2"
down_revision: Union[str, Sequence[str], None] = "c01f9f74b210"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE session_records ALTER COLUMN driver_code TYPE VARCHAR(64)")


def downgrade() -> None:
    op.execute("ALTER TABLE session_records ALTER COLUMN driver_code TYPE VARCHAR(16)")
