"""Add automatic vote resolution as a separate committee setting

Revision ID: 0157_2026.12.10_9e3f47ee
Revises: 0156_2026.12.07_5c2d7b91
Create Date: 2026-12-10 16:28:38.575516+00:00
"""

import collections.abc as abc
from typing import Final

import alembic.op as op
import sqlalchemy

revision: str = "0157_2026.12.10_9e3f47ee"
down_revision: str | None = "0156_2026.12.07_5c2d7b91"
branch_labels: str | abc.Sequence[str] | None = None
depends_on: str | abc.Sequence[str] | None = None

_ACTION_ENUM: Final = sqlalchemy.Enum(
    "ARCHIVE",
    "DELETE",
    "EMAIL_VOTING",
    "TRUSTED_VOTING",
    "TRUSTED_VOTING_MANUAL_RESOLUTION",
    "UNARCHIVE",
    name="approvalaction",
)
_ACTION_ENUM_PRIOR: Final = sqlalchemy.Enum(
    "ARCHIVE", "DELETE", "EMAIL_VOTING", "TRUSTED_VOTING", "UNARCHIVE", name="approvalaction"
)

# A resolver for one of these requests may still be queued, or active if its worker stopped
_DELETE_MANUAL_RESOLUTION_RESOLVERS: Final = sqlalchemy.text("""
    DELETE FROM task WHERE task_type = 'CAP_APPROVAL_RESOLVE' AND status IN ('QUEUED', 'ACTIVE')
    AND json_extract(task_args, '$.approval_request_id') IN (
        SELECT id FROM approvalrequest WHERE action = 'TRUSTED_VOTING_MANUAL_RESOLUTION'
    )
""")

# Every streamlined committee resolved its votes automatically until now, so it keeps doing so
# A committee that CAP turned back to email voting records that automatic resolution is off
_RECORD_AUTOMATIC_VOTE_RESOLUTION: Final = sqlalchemy.text("""
    UPDATE committee SET automatic_vote_resolution = (vote_mode = 'TRUSTED')
    WHERE vote_mode IS NOT NULL
""")


def downgrade() -> None:
    connection = op.get_bind()
    manual_key = connection.scalar(
        sqlalchemy.text(
            "SELECT key FROM committee WHERE vote_mode = 'TRUSTED' AND automatic_vote_resolution IS NOT 1 LIMIT 1"
        )
    )
    if manual_key is not None:
        raise RuntimeError(
            f"Committee {manual_key} uses streamlined voting without automatic resolution,"
            " which the prior revision would resolve automatically"
        )
    active_id = connection.scalar(
        sqlalchemy.text(
            "SELECT id FROM approvalrequest WHERE action = 'TRUSTED_VOTING_MANUAL_RESOLUTION'"
            " AND status IN ('PENDING', 'APPROVED') LIMIT 1"
        )
    )
    if active_id is not None:
        raise RuntimeError(f"Vote mode approval request {active_id} is still active; resolve it before migrating")
    op.execute(_DELETE_MANUAL_RESOLUTION_RESOLVERS)
    op.execute(sqlalchemy.text("DELETE FROM approvalrequest WHERE action = 'TRUSTED_VOTING_MANUAL_RESOLUTION'"))

    with op.batch_alter_table("committee", schema=None) as batch_op:
        batch_op.drop_column("automatic_vote_resolution")

    with op.batch_alter_table("approvalrequest", schema=None) as batch_op:
        batch_op.alter_column("action", existing_type=_ACTION_ENUM, type_=_ACTION_ENUM_PRIOR, existing_nullable=False)


def upgrade() -> None:
    with op.batch_alter_table("approvalrequest", schema=None) as batch_op:
        batch_op.alter_column("action", existing_type=_ACTION_ENUM_PRIOR, type_=_ACTION_ENUM, existing_nullable=False)

    with op.batch_alter_table("committee", schema=None) as batch_op:
        batch_op.add_column(sqlalchemy.Column("automatic_vote_resolution", sqlalchemy.Boolean(), nullable=True))
    op.execute(_RECORD_AUTOMATIC_VOTE_RESOLUTION)
