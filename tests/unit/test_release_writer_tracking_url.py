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
import pathlib
import unittest.mock as mock

import pytest
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.db as db
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage as storage
import atr.storage.writers.release as release

PK, VK = safe.ProjectKey("project"), safe.VersionKey("1.0.0")
_URL = "https://github.com/apache/project/issues/1"


@pytest.fixture
async def data(tmp_path: pathlib.Path):
    engine = sqlalchemy.ext.asyncio.create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(sqlmodel.SQLModel.metadata.create_all)
        async with db.Session(engine, expire_on_commit=False) as session:
            yield session
    finally:
        await engine.dispose()


@pytest.mark.parametrize("tracking_url", [_URL, None])
@pytest.mark.parametrize("phase", list(sql.ReleasePhase))
async def test_set_tracking_url_only_updates_drafts(
    data: db.Session, phase: sql.ReleasePhase, tracking_url: str | None
):
    release_row = await _release(data, phase)
    writer, write_as = _writer(data)

    if phase == sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT:
        result = await writer.set_tracking_url(PK, VK, tracking_url)
        assert result is release_row
        expected = tracking_url
        write_as.append_to_audit_log.assert_called_once_with(
            asf_uid="tester",
            project_key="project",
            version="1.0.0",
            previous_tracking_url="https://example.org/old",
            tracking_url=tracking_url,
        )
    else:
        with pytest.raises(storage.AccessError) as exc:
            await writer.set_tracking_url(PK, VK, tracking_url)
        assert exc.value.status == 409
        expected = "https://example.org/old"
        write_as.append_to_audit_log.assert_not_called()

    await data.refresh(release_row)
    assert release_row.phase == phase
    assert release_row.tracking_url == expected
    # No revision, as the files have not changed
    assert await data.revision(release_key=release_row.key).get() is None


@pytest.mark.parametrize("url", ["http://example.org/1", "https:///no-host", "https://example.org/a b"])
async def test_set_tracking_url_refuses_bad_urls(data: db.Session, url: str):
    release_row = await _release(data, sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
    writer, _write_as = _writer(data)

    with pytest.raises(storage.AccessError) as exc:
        await writer.set_tracking_url(PK, VK, url)

    assert exc.value.status == 400
    await data.refresh(release_row)
    assert release_row.tracking_url == "https://example.org/old"


async def _release(data: db.Session, phase: sql.ReleasePhase) -> sql.Release:
    release_row = sql.Release(
        key=sql.release_key("project", "1.0.0"),
        project=sql.Project(
            key="project", name="Apache Project", committee=sql.Committee(key="project", name="Project")
        ),
        version="1.0.0",
        phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
        created=datetime.datetime.now(datetime.UTC),
        tracking_url="https://example.org/old",
    )
    data.add(release_row)
    await data.commit()
    await data.execute(sqlmodel.update(sql.Release).values(phase=phase).execution_options(synchronize_session=False))
    await data.commit()
    return release_row


def _writer(data: db.Session) -> tuple[release.CommitteeParticipant, mock.MagicMock]:
    write = mock.MagicMock()
    write.authorisation.asf_uid = "tester"
    write_as = mock.MagicMock()
    return release.CommitteeParticipant(write, write_as, data, "project"), write_as
