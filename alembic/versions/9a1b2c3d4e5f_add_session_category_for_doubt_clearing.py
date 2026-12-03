"""add session_category and related_session_number for doubt-clearing sessions

Revision ID: 9a1b2c3d4e5f
Revises: 4c2d8e1f6a90
Create Date: 2026-12-03

Additive, non-destructive migration extending ``sessions`` to distinguish
``regular`` sessions from ``doubt_clearing`` / additional recorded sessions.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "9a1b2c3d4e5f"
down_revision: Union[str, Sequence[str], None] = "4c2d8e1f6a90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    session_category_enum = postgresql.ENUM(
        "regular",
        "doubt_clearing",
        name="session_category",
        create_type=False,
    )
    session_category_enum.create(op.get_bind(), checkfirst=True)

    op.add_column(
        "sessions",
        sa.Column(
            "session_category",
            session_category_enum,
            server_default=sa.text("'regular'"),
            nullable=False,
        ),
    )
    op.add_column(
        "sessions",
        sa.Column(
            "related_session_number",
            sa.Integer(),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_sessions_session_category",
        "sessions",
        ["session_category"],
    )


def downgrade() -> None:
    op.drop_index("ix_sessions_session_category", table_name="sessions")
    op.drop_column("sessions", "related_session_number")
    op.drop_column("sessions", "session_category")

    session_category_enum = postgresql.ENUM(
        "regular",
        "doubt_clearing",
        name="session_category",
    )
    session_category_enum.drop(op.get_bind(), checkfirst=True)
