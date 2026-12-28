# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Add pending sign ins by the command line client

Revision ID: 0166_2026.12.28_5d1c9e3a
Revises: 0165_2026.12.20_7babc859
Create Date: 2026-12-28 23:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Revision identifiers, used by Alembic
revision: str = "0166_2026.12.28_5d1c9e3a"
down_revision: str | None = "0165_2026.12.20_7babc859"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "clientlogin",
        sa.Column("code_hash", sa.String(), nullable=False),
        sa.Column("asf_uid", sa.String(), nullable=False),
        sa.Column("challenge", sa.String(), nullable=False),
        sa.Column("created", sa.Integer(), nullable=False),
        sa.Column("expires", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("code_hash", name=op.f("pk_clientlogin")),
    )
    with op.batch_alter_table("clientlogin", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_clientlogin_asf_uid"), ["asf_uid"], unique=False)
        batch_op.create_index(batch_op.f("ix_clientlogin_expires"), ["expires"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("clientlogin", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_clientlogin_expires"))
        batch_op.drop_index(batch_op.f("ix_clientlogin_asf_uid"))

    op.drop_table("clientlogin")
