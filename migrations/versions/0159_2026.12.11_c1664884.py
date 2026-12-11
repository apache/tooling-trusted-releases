"""Add the setting that lets ATR upload a project's Maven signing keys to a keyserver

Revision ID: 0159_2026.12.11_c1664884
Revises: 0158_2026.12.11_7b4c1e2a
Create Date: 2026-12-11 17:31:31.561900+00:00
"""

import collections.abc as abc

import alembic.op as op
import sqlalchemy

revision: str = "0159_2026.12.11_c1664884"
down_revision: str | None = "0158_2026.12.11_7b4c1e2a"
branch_labels: str | abc.Sequence[str] | None = None
depends_on: str | abc.Sequence[str] | None = None


def downgrade() -> None:
    with op.batch_alter_table("projectsecurityoptions") as batch_op:
        batch_op.drop_column("keyserver_upload")


def upgrade() -> None:
    with op.batch_alter_table("projectsecurityoptions") as batch_op:
        batch_op.add_column(
            sqlalchemy.Column(
                "keyserver_upload", sqlalchemy.Boolean(), nullable=False, server_default=sqlalchemy.false()
            )
        )
