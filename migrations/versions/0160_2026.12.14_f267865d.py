"""Add identifications of the voters who sent email votes from unlinked addresses

Revision ID: 0160_2026.12.14_f267865d
Revises: 0159_2026.12.11_c1664884
Create Date: 2026-12-14 13:40:52.859884+00:00
"""

import collections.abc as abc

import alembic.op as op
import sqlalchemy

import atr.models.sql as sql

revision: str = "0160_2026.12.14_f267865d"
down_revision: str | None = "0159_2026.12.11_c1664884"
branch_labels: str | abc.Sequence[str] | None = None
depends_on: str | abc.Sequence[str] | None = None


def downgrade() -> None:
    op.drop_table("voteidentification")


def upgrade() -> None:
    op.create_table(
        "voteidentification",
        sqlalchemy.Column("release_key", sqlalchemy.String(), nullable=False),
        sqlalchemy.Column("asf_eid", sqlalchemy.String(), nullable=False),
        sqlalchemy.Column("voter_asf_uid", sqlalchemy.String(), nullable=False),
        sqlalchemy.Column("asf_uid", sqlalchemy.String(), nullable=False),
        sqlalchemy.Column("created", sql.UTCDateTime(timezone=True), nullable=False),
        sqlalchemy.ForeignKeyConstraint(
            ["release_key"],
            ["release.key"],
            name=op.f("fk_voteidentification_release_key_release"),
            ondelete="CASCADE",
        ),
        sqlalchemy.PrimaryKeyConstraint("release_key", "asf_eid", name=op.f("pk_voteidentification")),
    )
