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

"""Add a level to the site banner

Revision ID: 0165_2026.12.20_7babc859
Revises: 0164_2026.12.18_79fc9a83
Create Date: 2026-12-20 12:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Revision identifiers, used by Alembic
revision: str = "0165_2026.12.20_7babc859"
down_revision: str | None = "0164_2026.12.18_79fc9a83"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # SQLModel persists enums by member name, so the column holds names such as INFO, not values
    with op.batch_alter_table("banner", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "level",
                sa.Enum("INFO", "NEUTRAL", "SUCCESS", "WARNING", "DANGER", name="bannerlevel"),
                nullable=False,
                server_default="INFO",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("banner", schema=None) as batch_op:
        batch_op.drop_column("level")
