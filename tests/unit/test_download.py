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
import unittest.mock as mock

import pytest
import quart
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.blueprints.common as common
import atr.blueprints.get as get
import atr.db as db
import atr.errors as errors
import atr.get.download as download
import atr.models.safe as safe
import atr.models.sql as sql


@pytest.fixture
async def revision_client(monkeypatch, tmp_path):
    engine = sqlalchemy.ext.asyncio.create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(sqlmodel.SQLModel.metadata.create_all)
    maker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    async with maker() as data:
        project = sql.Project(key="test", name="Apache Test", committee=sql.Committee(key="test", name="Test"))
        data.add(
            sql.Release(
                project=project,
                project_key="test",
                version="0.1",
                phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
                created=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
            )
        )
        await data.flush()
        data.add(
            sql.Task(
                task_type=sql.TaskType.VOTE_INITIATE,
                task_args={"revision_number": safe.RevisionNumber("00002")},
                asf_uid="test",
                project_key="test",
                version_key="0.1",
            )
        )
        await data.commit()
    for number in ("00002", "00003"):
        (tmp_path / "test" / "0.1" / number / "src").mkdir(parents=True)
        (tmp_path / "test" / "0.1" / number / "src" / "a.txt").write_text(number)
    monkeypatch.setattr(db, "session", maker)
    monkeypatch.setattr(common, "authenticate_public", mock.AsyncMock(return_value=None))
    monkeypatch.setattr(download.paths, "get_unfinished_dir", lambda: safe.StatePath(tmp_path))
    monkeypatch.setattr(download.template, "blank", mock.AsyncMock(side_effect=lambda _title, content: str(content)))
    app = quart.Quart(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(get._BLUEPRINT)
    app.register_error_handler(errors.ASFQuartException, lambda error: (str(error), error.errorcode))
    yield app.test_client()
    await engine.dispose()


@pytest.mark.parametrize(
    "phase",
    [sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT, sql.ReleasePhase.RELEASE_CANDIDATE, sql.ReleasePhase.RELEASE_PREVIEW],
)
async def test_path_empty_lists_release_root(monkeypatch, tmp_path, phase):
    (tmp_path / "README.txt").write_text("Release files")
    (tmp_path / "src").mkdir()
    release = sql.Release(project_key="test", version="0.1", phase=phase)
    data = mock.MagicMock()
    data.__aenter__.return_value = data
    data.release.return_value.demand = mock.AsyncMock(return_value=release)
    data.release.return_value.get = mock.AsyncMock(return_value=release)
    monkeypatch.setattr(common, "authenticate_public", mock.AsyncMock(return_value=None))
    monkeypatch.setattr(download.db, "session", lambda: data)
    monkeypatch.setattr(download.paths, "release_directory", lambda _: safe.StatePath(tmp_path))
    app = quart.Quart(__name__)
    app.config["TESTING"] = True
    app.add_url_rule(
        "/download/path/<project_key>/<version_key>",
        endpoint=download.path_empty.endpoint,
        view_func=download.path_empty,
    )
    app.add_url_rule(
        "/download/path/<project_key>/<version_key>/<path:file_path>",
        endpoint=download.path.endpoint,
        view_func=download.path,
    )

    response = await app.test_client().get("/download/path/test/0.1")

    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert '<a href="/download/path/test/0.1/README.txt">README.txt</a>' in body
    assert '<a href="/download/path/test/0.1/src">src/</a>' in body
    assert "../" not in body


async def test_revision_is_gone_once_released(revision_client):
    async with db.session() as data:
        release = await data.release(project_key="test", version="0.1").demand(RuntimeError("missing release"))
        release.phase = sql.ReleasePhase.RELEASE
        release.voted_revision_number = "00003"
        await data.commit()

    for number in ("00002", "00003"):
        for url in (f"revision/test/0.1/{number}/src/a.txt", f"sh/test/0.1/{number}", f"urls/test/0.1/{number}"):
            response = await revision_client.get(f"/download/{url}")
            body = await response.get_data(as_text=True)
            assert response.status_code == 410
            assert f'href="/manifest/test/0.1/{number}"' in body
            assert 'href="/download/path/test/0.1"' in body
    assert (await revision_client.get("/download/revision/test/0.1/00001")).status_code == 404


async def test_revision_serves_only_a_voted_revision(revision_client):
    base = "/download/revision/test/0.1/00002"

    response = await revision_client.get(f"{base}/src/a.txt")
    assert await response.get_data(as_text=True) == "00002"
    assert response.headers["Cache-Control"] == "no-store"
    listing = await (await revision_client.get(f"{base}/src")).get_data(as_text=True)
    assert f'<a href="{base}">../</a>' in listing
    assert f'<a href="{base}/src/a.txt">a.txt</a>' in listing
    urls = await (await revision_client.get("/download/urls/test/0.1/00002")).get_data(as_text=True)
    assert urls == f"http://localhost{base}/src/a.txt src/a.txt\n"
    script = await (await revision_client.get("/download/sh/test/0.1/00002")).get_data(as_text=True)
    assert "/download/urls/test/0.1/00002" in script
    assert (await revision_client.get(f"{base}/missing.txt")).status_code == 404
    for url in ("revision/test/0.1/00003/src/a.txt", "sh/test/0.1/00003", "urls/test/0.1/00003"):
        assert (await revision_client.get(f"/download/{url}")).status_code == 404
