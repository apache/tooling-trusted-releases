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

import datetime
from collections.abc import AsyncIterator

import pytest
import sqlalchemy
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.construct as construct
import atr.db as db
import atr.db.interaction as interaction
import atr.models.sql as sql

_NOW = datetime.datetime(2026, 12, 2, 12, 0, 0, tzinfo=datetime.UTC)


@pytest.fixture
async def data() -> AsyncIterator[db.Session]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(sqlmodel.SQLModel.metadata.create_all)
    maker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    async with maker() as session:
        session.add(sql.Committee(key="alpha", name="Alpha"))
        session.add(sql.Committee(key="beta", name="Beta"))
        session.add(sql.Project(key="alpha-one", name="Apache Alpha One", committee_key="alpha"))
        session.add(sql.Project(key="alpha-two", name="Apache Alpha Two", committee_key="alpha"))
        session.add(sql.Project(key="beta", name="Apache Beta", committee_key="beta"))
        await session.commit()
        yield session
    await engine.dispose()


def _release(project: str, phase: sql.ReleasePhase, vote_started: datetime.datetime | None = None) -> sql.Release:
    return sql.Release(
        key=f"{project}-1.0.0",
        project_key=project,
        version="1.0.0",
        phase=phase,
        created=_NOW,
        released=_NOW if (phase == sql.ReleasePhase.RELEASE) else None,
        vote_started=vote_started,
    )


async def test_a_committee_with_only_catalogued_releases_has_not_used_atr(data) -> None:
    data.add(_release("alpha-one", sql.ReleasePhase.RELEASE))
    data.add(sql.Artifact(project_key="alpha-one", version="1.0.0", artifact_path="a-1.0.0.tar.gz", managed=False))
    await data.commit()
    assert await interaction.committee_has_used_atr(data, "alpha") is False


async def test_a_draft_in_any_of_its_projects_counts_as_use(data) -> None:
    data.add(_release("alpha-two", sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT))
    await data.commit()
    assert await interaction.committee_has_used_atr(data, "alpha") is True


async def test_a_vote_started_in_atr_counts_as_use(data) -> None:
    data.add(_release("alpha-one", sql.ReleasePhase.RELEASE, vote_started=_NOW))
    await data.commit()
    assert await interaction.committee_has_used_atr(data, "alpha") is True


async def test_an_artifact_published_by_atr_counts_as_use(data) -> None:
    data.add(sql.Artifact(project_key="alpha-two", version="0.5.0", artifact_path="a-0.5.0.tar.gz", managed=True))
    await data.commit()
    assert await interaction.committee_has_used_atr(data, "alpha") is True


async def test_another_committee_using_atr_does_not_count(data) -> None:
    data.add(_release("beta", sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT))
    await data.commit()
    assert await interaction.committee_has_used_atr(data, "alpha") is False


def test_the_first_draft_notice_goes_to_tooling_and_says_who_started_what() -> None:
    committee = sql.Committee(key="alpha", name="Alpha")
    project = sql.Project(key="alpha-one", name="Apache Alpha One", committee_key="alpha")
    send = construct.first_draft_notification(committee, project, "1.0.0", "rmanager", _NOW)
    assert send.email_to == "private@tooling.apache.org"
    assert not send.email_cc
    assert "Alpha" in send.subject
    for expected in ("Alpha One", "1.0.0", "rmanager"):
        assert expected in send.body
