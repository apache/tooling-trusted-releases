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

"""Allow gate requests without a workflow run, for Go tags

Revision ID: 0164_2026.12.18_79fc9a83
Revises: 0163_2026.12.16_72c354d6
Create Date: 2026-12-18 13:12:32.779214+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Revision identifiers, used by Alembic
revision: str = "0164_2026.12.18_79fc9a83"
down_revision: str | None = "0163_2026.12.16_72c354d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("gaterequest", schema=None) as batch_op:
        batch_op.alter_column("run_id", existing_type=sa.Integer(), nullable=True)
        batch_op.alter_column("run_attempt", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    request_id = op.get_bind().scalar(sa.text("SELECT id FROM gaterequest WHERE run_id IS NULL LIMIT 1"))
    if request_id is not None:
        raise RuntimeError(f"Gate request {request_id} is for a Go tag, which the prior revision cannot record")
    with op.batch_alter_table("gaterequest", schema=None) as batch_op:
        batch_op.alter_column("run_attempt", existing_type=sa.Integer(), nullable=False)
        batch_op.alter_column("run_id", existing_type=sa.Integer(), nullable=False)
