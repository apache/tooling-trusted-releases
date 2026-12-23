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
import inspect
import pathlib
from collections.abc import AsyncIterator

import pytest
import sqlalchemy.ext.asyncio
import sqlmodel
import werkzeug.exceptions as exceptions

import atr.api as api
import atr.attestable as attestable
import atr.db as db
import atr.db.interaction as interaction
import atr.models.api
import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths

_CREATED = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
_PROJECT = safe.ProjectKey("example")
_REVISION = safe.RevisionNumber("00002")
_VERSION = safe.VersionKey("1.0")


@pytest.fixture
async def finished_release(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> AsyncIterator[None]:
    engine = sqlalchemy.ext.asyncio.create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(sqlmodel.SQLModel.metadata.create_all)
    maker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    async with maker() as data:
        project = sql.Project(key="example", name="Apache Example", committee=sql.Committee(key="example"))
        release = sql.Release(project=project, version="1.0", phase=sql.ReleasePhase.RELEASE, created=_CREATED)
        data.add(release)
        await data.flush()
        data.add_all([_check_result("old", "h1"), _check_result("one", "h2"), _check_result("two", "h2")])
        await data.commit()
    monkeypatch.setattr(db, "session", maker)
    monkeypatch.setattr(paths, "get_attestable_dir", lambda: safe.StatePath(tmp_path))
    yield
    await engine.dispose()


async def test_finished_release_pages_through_the_last_checked_revision(finished_release: None) -> None:
    for revision, inputs_hash in ((safe.RevisionNumber("00001"), "h1"), (_REVISION, "h2")):
        await attestable.write_checks_data(_PROJECT, _VERSION, revision, "example-1.0.tar.gz", {"checker": inputs_hash})

    async with db.session() as data:
        assert await interaction.published_checks(data, await data.release().all()) == {"example-1.0"}
    first, _ = await inspect.unwrap(api.checks_list)(
        "checks/list", _PROJECT, _VERSION, atr.models.api.ChecksListQuery(limit=1)
    )
    second, _ = await inspect.unwrap(api.checks_list_revision)(
        "checks/list", _PROJECT, _VERSION, _REVISION, atr.models.api.ChecksListQuery(offset=1)
    )

    assert [(page["checks_revision"], page["count"]) for page in (first, second)] == [("00002", 2), ("00002", 2)]
    assert [[check["message"] for check in page["checks"]] for page in (first, second)] == [["two"], ["one"]]


async def test_finished_release_without_recorded_checks_is_not_found(finished_release: None) -> None:
    query_args = atr.models.api.ChecksListQuery()

    async with db.session() as data:
        assert await interaction.published_checks(data, await data.release().all()) == set()
    with pytest.raises(exceptions.NotFound):
        await inspect.unwrap(api.checks_list)("checks/list", _PROJECT, _VERSION, query_args)
    with pytest.raises(exceptions.NotFound):
        await inspect.unwrap(api.checks_list_revision)("checks/list", _PROJECT, _VERSION, _REVISION, query_args)


async def test_release_checked_on_dist_lists_results_without_a_revision(finished_release: None) -> None:
    async with db.session() as data:
        data.add_all([_check_result(message, None, revision_number=None) for message in ("three", "four")])
        await data.commit()
        checked = await interaction.published_checks(data, await data.release().all())

    page, _ = await inspect.unwrap(api.checks_list)(
        "checks/list", _PROJECT, _VERSION, atr.models.api.ChecksListQuery(offset=1)
    )

    assert checked == {"example-1.0"}
    assert (page["checks_revision"], page["count"]) == (None, 2)
    assert [check["message"] for check in page["checks"]] == ["four"]


def _check_result(
    message: str, inputs_hash: str | None, revision_number: str | None = str(_REVISION)
) -> sql.CheckResult:
    return sql.CheckResult(
        release_key="example-1.0",
        revision_number=revision_number,
        checker="checker",
        primary_rel_path="example-1.0.tar.gz",
        created=_CREATED,
        status=sql.CheckResultStatus.NOTE,
        message=message,
        data={},
        inputs_hash=inputs_hash,
    )
