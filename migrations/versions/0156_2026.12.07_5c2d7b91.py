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

"""Add the table of dist releases held for review

Revision ID: 0156_2026.12.07_5c2d7b91
Revises: 0155_2026.12.02_4e1a9c7d
Create Date: 2026-12-07 19:10:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import atr.models.sql as sql

# Revision identifiers, used by Alembic
revision: str = "0156_2026.12.07_5c2d7b91"
down_revision: str | None = "0155_2026.12.02_4e1a9c7d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "distheldrelease",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("area", sa.String(), nullable=False),
        sa.Column("committee_key", sa.String(), nullable=True),
        sa.Column("subproject", sa.String(), nullable=True),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.Column("released", sql.UTCDateTime(timezone=True), nullable=False),
        sa.Column("archived", sql.UTCDateTime(timezone=True), nullable=True),
        sa.Column("created", sql.UTCDateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["committee_key"], ["committee.key"], name=op.f("fk_distheldrelease_committee_key_committee")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_distheldrelease")),
    )


def downgrade() -> None:
    op.drop_table("distheldrelease")
