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
import unittest.mock as mock

import pydantic
import pytest
import werkzeug.exceptions as exceptions

import atr.api as api
import atr.models.api as models_api
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage as storage

PK, VK = safe.ProjectKey("project"), safe.VersionKey("1.0.0")
_URL = "https://github.com/apache/project/issues/1"


@pytest.fixture
def set_tracking_url() -> mock.AsyncMock:
    release = sql.Release(
        key="project-1.0.0",
        project_key="project",
        version="1.0.0",
        phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
        created=datetime.datetime.now(datetime.UTC),
        tracking_url=_URL,
    )
    return mock.AsyncMock(return_value=release)


@pytest.fixture
def storage_write(monkeypatch: pytest.MonkeyPatch, set_tracking_url: mock.AsyncMock) -> mock.MagicMock:
    wacp = mock.MagicMock()
    wacp.release.set_tracking_url = set_tracking_url
    write = mock.AsyncMock()
    write.as_project_committee_participant = mock.AsyncMock(return_value=wacp)
    cm = mock.AsyncMock()
    cm.__aenter__.return_value = write
    patched = mock.MagicMock(return_value=cm)
    monkeypatch.setattr(api.storage, "write", patched)
    monkeypatch.setattr(api, "_jwt_asf_uid", lambda: "tester")
    return patched


@pytest.mark.parametrize(("given", "expected"), [(f" {_URL} ", _URL), (None, None), ("", None)])
async def test_release_tracking_sets_for_the_caller(
    set_tracking_url: mock.AsyncMock, storage_write: mock.MagicMock, given: str | None, expected: str | None
):
    args = models_api.ReleaseTrackingArgs.model_validate({"project": PK, "version": VK, "url": given})

    body, status = await inspect.unwrap(api.release_tracking)(_release_tracking="release/tracking", data=args)

    assert status == 200
    assert body["endpoint"] == "/release/tracking"
    assert body["release"]["tracking_url"] == _URL
    set_tracking_url.assert_awaited_once_with(PK, VK, expected)
    storage_write.assert_called_once_with("tester")


@pytest.mark.parametrize("url", ["http://example.org/1", "ftp://example.org/1", "https://", "https://a.org/a b"])
def test_release_tracking_args_refuse_bad_urls(url: str):
    with pytest.raises(pydantic.ValidationError):
        models_api.ReleaseTrackingArgs.model_validate({"project": PK, "version": VK, "url": url})


@pytest.mark.parametrize(
    ("status", "expected"), [(400, exceptions.BadRequest), (404, exceptions.NotFound), (409, exceptions.Conflict)]
)
async def test_release_tracking_maps_writer_errors(
    set_tracking_url: mock.AsyncMock,
    storage_write: mock.MagicMock,
    status: int,
    expected: type[exceptions.HTTPException],
):
    set_tracking_url.side_effect = storage.AccessError("No", status=status)
    args = models_api.ReleaseTrackingArgs(project=PK, version=VK, url=_URL)

    with pytest.raises(expected):
        await inspect.unwrap(api.release_tracking)(_release_tracking="release/tracking", data=args)
