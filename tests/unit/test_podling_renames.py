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

import contextlib
import datetime
import types
import unittest.mock as mock
from collections.abc import AsyncIterator

import pytest
import sqlalchemy.event
import sqlalchemy.ext.asyncio
import sqlalchemy.pool
import sqlmodel

import atr.datasources.apache as apache
import atr.db as db
import atr.models.sql as sql
import atr.storage as storage
import atr.storage.writers.catalogue as catalogue


@pytest.fixture
async def data(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[db.Session]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )

    @sqlalchemy.event.listens_for(engine.sync_engine, "connect")
    def _fk_on(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as connection:
        await connection.run_sync(sqlmodel.SQLModel.metadata.create_all)
    factory = sqlalchemy.ext.asyncio.async_sessionmaker(engine, class_=db.Session, expire_on_commit=False)
    monkeypatch.setattr(db, "_global_atr_sessionmaker", factory)

    # The real catalogue writer, without the system identity's LDAP lookup or the audit log
    @contextlib.asynccontextmanager
    async def write_as_system(service_cls: type) -> AsyncIterator[types.SimpleNamespace]:
        assert service_cls is storage.WriteAsPodlingRenameService
        async with factory() as session:
            writer = object.__new__(catalogue.FoundationAdmin)
            writer._FoundationAdmin__data = session
            writer._FoundationAdmin__asf_uid = "system"
            writer._FoundationAdmin__write_as = mock.MagicMock()
            yield types.SimpleNamespace(
                catalogue_move_project=writer.move_project, catalogue_rename_project=writer.rename_project
            )

    monkeypatch.setattr(apache.storage, "write_as_system", write_as_system)
    async with factory() as session:
        yield session
    await engine.dispose()


def _podlings(*podlings: str) -> list[apache.Podling]:
    return apache.parse_podlings("<podlings>" + "".join(podlings) + "</podlings>")


(OTAVA,) = _podlings('<podling name="Otava" status="current" resource="otava" resourceAliases="hunter" />')
LDAP = {
    "otava": apache.LDAPProject.model_validate(
        {
            "name": "otava",
            "createTimestamp": "20261201000000Z",
            "modifyTimestamp": "20261201000000Z",
            "member_count": 1,
            "owner_count": 1,
            "members": ["alice"],
            "owners": ["alice"],
        }
    )
}


async def _seed_rename(data: db.Session) -> None:
    # Hunter was renamed Otava, and the metadata update has made the Otava podling without a project
    data.add_all(
        [
            sql.Committee(key="hunter", name="Hunter", is_podling=True),
            sql.Committee(key="otava", name="Otava", is_podling=True),
        ]
    )
    await data.commit()
    data.add(
        sql.Project(
            key="hunter",
            name="Apache Hunter",
            committee_key="hunter",
            description="Change detection",
            version_method=sql.VersionMethod.SEMVER,
        )
    )
    await data.commit()


async def _seed_release_under_way(data: db.Session, project_key: str) -> None:
    data.add(
        sql.Release(
            key=f"{project_key}-1.0.0",
            project_key=project_key,
            cycle_key=f"{project_key}-default",
            version="1.0.0",
            phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
            created=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        )
    )
    await data.commit()
    data.add(
        sql.Revision(
            key=f"{project_key}-1.0.0 00001",
            release_key=f"{project_key}-1.0.0",
            asfuid="alice",
            phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
        )
    )
    await data.commit()


async def _committee(data: db.Session, key: str) -> sql.Committee:
    data.expire_all()
    return await data.committee(key=key).demand(AssertionError(f"Missing {key}"))


@pytest.mark.asyncio
async def test_update_renames_renames_the_old_project_into_place(data) -> None:
    await _seed_rename(data)

    renames = await apache._update_renames({"hunter": OTAVA}, LDAP)

    assert renames == [apache._Rename(old="hunter", new="otava", moved=("otava",))]
    data.expire_all()
    assert await data.project(key="hunter").get() is None
    project = await data.project(key="otava").demand(AssertionError("Missing otava"))
    # The project keeps what it had under its old key
    assert (project.name, project.committee_key) == ("Apache Otava", "otava")
    assert (project.description, project.version_method) == ("Change detection", sql.VersionMethod.SEMVER)
    hunter = await _committee(data, "hunter")
    assert hunter.is_archived is True
    assert hunter.archived is not None


@pytest.mark.asyncio
async def test_update_renames_moves_other_projects_across(data) -> None:
    await _seed_rename(data)
    data.add(sql.Project(key="hunter-site", name="Apache Hunter Site", committee_key="hunter"))
    await data.commit()

    renames = await apache._update_renames({"hunter": OTAVA}, LDAP)

    assert renames[0].moved == ("otava", "hunter-site")
    site = await data.project(key="hunter-site").demand(AssertionError("Missing hunter-site"))
    assert site.committee_key == "otava"


@pytest.mark.asyncio
async def test_update_renames_waits_for_ldap(data) -> None:
    await _seed_rename(data)

    renames = await apache._update_renames({"hunter": OTAVA}, {})

    assert renames == []
    assert await data.project(key="hunter").get() is not None
    assert (await _committee(data, "hunter")).is_archived is False


@pytest.mark.asyncio
async def test_update_renames_leaves_a_release_under_way(data) -> None:
    await _seed_rename(data)
    data.add(sql.Project(key="hunter-site", name="Apache Hunter Site", committee_key="hunter"))
    await data.commit()
    await _seed_release_under_way(data, "hunter")

    (rename,) = await apache._update_renames({"hunter": OTAVA}, LDAP)

    # The other project still moves, and the old committee stays for an admin
    assert rename.moved == ("hunter-site",)
    assert len(rename.refused) == 1
    assert rename.refused[0].startswith("hunter (Project 'hunter' has live release-workflow data")
    assert not rename.refused[0].endswith(".)")
    assert (await _committee(data, "hunter")).is_archived is False


@pytest.mark.asyncio
async def test_renamed_podlings_only_treats_old_podling_names_as_renames(data) -> None:
    await _seed_rename(data)
    data.add_all(
        [
            # The PMC a podling graduated as, a podling still listed in podlings.xml, and one already archived
            sql.Committee(key="oltu", is_podling=False),
            sql.Committee(key="ode", is_podling=True),
            sql.Committee(key="dlab", is_podling=True, is_archived=True),
        ]
    )
    await data.commit()
    otava = _podlings(
        '<podling name="Otava" status="current" resource="otava" resourceAliases="Hunter, oltu, ode, dlab, gone" />'
    )

    renamed = await apache._renamed_podlings(data, otava, {"otava", "ode"})

    assert list(renamed) == ["hunter"]


@pytest.mark.asyncio
async def test_renamed_podlings_skips_an_old_name_claimed_twice(data) -> None:
    await _seed_rename(data)
    claimants = _podlings(
        '<podling name="Otava" status="current" resource="otava" resourceAliases="hunter" />',
        '<podling name="Other" status="current" resource="other" resourceAliases="hunter" />',
    )

    assert await apache._renamed_podlings(data, claimants, {"otava", "other"}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rename", "level", "wording"),
    [
        (apache._Rename(old="hunter", new="otava", moved=("otava",)), "info", "committee is archived"),
        (
            apache._Rename(old="hunter", new="otava", refused=("hunter (no)",)),
            "warning",
            "couldn't move these projects to otava: hunter (no). Move them by hand",
        ),
    ],
)
async def test_notify_rename_tells_each_admin(
    monkeypatch: pytest.MonkeyPatch, rename: apache._Rename, level: str, wording: str
) -> None:
    monkeypatch.setattr(apache.cache, "admins_get_async", mock.AsyncMock(return_value=frozenset({"alice"})))
    user = mock.AsyncMock()
    monkeypatch.setattr(apache.notify, "user", user)

    await apache._notify_rename(rename)

    (call,) = user.await_args_list
    assert wording in call.args[1]
    assert call.args[2] == sql.NotificationLevel(level)
    assert call.kwargs == {"is_admin": True}
