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

"""Record who committed each catalogued artifact to dist

Revision ID: 0162_2026.12.14_52ee5dfd
Revises: 0161_2026.12.14_4f8a2d6c
Create Date: 2026-12-14 16:53:24.424008+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Revision identifiers, used by Alembic
revision: str = "0162_2026.12.14_52ee5dfd"
down_revision: str | None = "0161_2026.12.14_4f8a2d6c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("artifact", schema=None) as batch_op:
        batch_op.add_column(sa.Column("svn_committer", sa.String(), nullable=True))
    with op.batch_alter_table("distheldrelease", schema=None) as batch_op:
        batch_op.add_column(sa.Column("commits", sa.JSON(), nullable=False, server_default="{}"))


def downgrade() -> None:
    with op.batch_alter_table("distheldrelease", schema=None) as batch_op:
        batch_op.drop_column("commits")
    with op.batch_alter_table("artifact", schema=None) as batch_op:
        batch_op.drop_column("svn_committer")
