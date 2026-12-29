"""Replace the license check mode Both with RAT, and make RAT the default

Revision ID: 0166_2026.12.29_4cf41ee7
Revises: 0165_2026.12.20_7babc859
Create Date: 2026-12-29 14:36:16.862307+00:00
"""

import collections.abc as abc

import alembic.op as op

# Revision identifiers, used by Alembic
revision: str = "0166_2026.12.29_4cf41ee7"
down_revision: str | None = "0165_2026.12.20_7babc859"
branch_labels: str | abc.Sequence[str] | None = None
depends_on: str | abc.Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE releasepolicy SET license_check_mode = 'RAT' WHERE license_check_mode = 'BOTH'")
    # A policy column holds the name of the mode, and a cycle's settings hold its value
    op.execute(
        "UPDATE cycleoverrides SET settings = json_set(settings, '$.license_check_mode', 'RAT')"
        " WHERE json_extract(settings, '$.license_check_mode') = 'Both'"
    )
    with op.batch_alter_table("releasepolicy", schema=None) as batch_op:
        batch_op.alter_column("license_check_mode", existing_nullable=False, server_default="RAT")


def downgrade() -> None:
    op.execute("UPDATE releasepolicy SET license_check_mode = 'LIGHTWEIGHT' WHERE license_check_mode = 'PRE_CHECKED'")
    op.execute(
        "UPDATE cycleoverrides SET settings = json_set(settings, '$.license_check_mode', 'Lightweight')"
        " WHERE json_extract(settings, '$.license_check_mode') = 'Pre-checked'"
    )
    with op.batch_alter_table("releasepolicy", schema=None) as batch_op:
        batch_op.alter_column("license_check_mode", existing_nullable=False, server_default="BOTH")
