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

import json
import unittest.mock as mock

import pytest
import quart

import atr.models.safe as safe
import atr.post.upload as upload


@pytest.fixture
def app():
    app = quart.Quart(__name__)
    app.secret_key = "test"
    app.config["TESTING"] = True
    return app


@pytest.mark.asyncio
async def test_add_files_html_redirect_on_success(app):
    redirect_response = mock.MagicMock()
    session = mock.AsyncMock()
    session.redirect = mock.AsyncMock(return_value=redirect_response)

    storage_write = _mock_storage_write(None, 2, False)

    with (
        mock.patch.object(upload.storage, "write", storage_write),
        mock.patch.object(upload, "_upload_source_override", mock.AsyncMock(return_value=upload.db.NOT_SET)),
    ):
        async with app.test_request_context("/upload/test/1.0"):
            result = await upload._add_files(
                session,
                mock.MagicMock(),
                mock.MagicMock(),
                mock.MagicMock(),
                wants_json=False,
            )

    assert result is redirect_response
    session.redirect.assert_called_once()


@pytest.mark.asyncio
async def test_add_files_json_creation_error(app):
    storage_write = _mock_storage_write("No files provided", 0, False)

    with (
        mock.patch.object(upload.storage, "write", storage_write),
        mock.patch.object(upload, "_upload_source_override", mock.AsyncMock(return_value=upload.db.NOT_SET)),
    ):
        async with app.test_request_context("/upload/test/1.0"):
            result = await upload._add_files(
                mock.AsyncMock(),
                mock.MagicMock(),
                mock.MagicMock(),
                mock.MagicMock(),
                wants_json=True,
            )

    response, status = result
    assert status == 400
    data = json.loads(await response.data)
    assert data["ok"] is False
    assert data["message"] == "No files provided"


@pytest.mark.asyncio
async def test_add_files_json_success(app):
    storage_write = _mock_storage_write(None, 2, False)

    with (
        mock.patch.object(upload.storage, "write", storage_write),
        mock.patch.object(upload.util, "as_url", return_value="/compose/test/1.0"),
        mock.patch.object(upload, "_upload_source_override", mock.AsyncMock(return_value=upload.db.NOT_SET)),
    ):
        async with app.test_request_context("/upload/test/1.0"):
            result = await upload._add_files(
                mock.AsyncMock(),
                mock.MagicMock(),
                mock.MagicMock(),
                mock.MagicMock(),
                wants_json=True,
            )

    response, status = result
    assert status == 200
    data = json.loads(await response.data)
    assert data["ok"] is True
    assert data["next_url"] == "/compose/test/1.0"
    assert "2 files" in data["message"]


@pytest.mark.asyncio
async def test_add_files_json_unexpected_error_includes_traceback(app):
    storage_write = mock.MagicMock(side_effect=RuntimeError("Storage unavailable"))

    with (
        mock.patch.object(upload.storage, "write", storage_write),
        mock.patch.object(upload, "_upload_source_override", mock.AsyncMock(return_value=upload.db.NOT_SET)),
    ):
        async with app.test_request_context("/upload/test/1.0"):
            result = await upload._add_files(
                mock.AsyncMock(),
                mock.MagicMock(),
                mock.MagicMock(),
                mock.MagicMock(),
                wants_json=True,
            )

    response, status = result
    assert status == 500
    data = json.loads(await response.data)
    assert data["ok"] is False
    assert data["message"] == "Error adding file."
    assert data["exception_type"] == "RuntimeError"
    assert "_add_files" in data["traceback"]
    assert "Storage unavailable" not in (await response.get_data(as_text=True))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repositories", "commit_hash", "expected"),
    [
        ({"apache/test"}, "a" * 40, "a" * 40),
        # The hash is optional even with a GitHub repository, and the compare check raises a concern instead
        ({"apache/test"}, None, upload.db.NOT_SET),
        (set(), None, upload.db.NOT_SET),
        (set(), "b" * 40, "b" * 40),
        # With several repositories the source is declared per archive, so a hash here is ignored
        ({"apache/first", "apache/second"}, "c" * 40, upload.db.NOT_SET),
    ],
)
async def test_upload_source_override_by_repository_count(repositories: set[str], commit_hash: str | None, expected):
    session = _session_with_repositories(repositories)
    add_form = mock.MagicMock()
    add_form.commit_hash = safe.CommitHash(commit_hash) if (commit_hash is not None) else None
    with mock.patch.object(upload.db, "session", _mock_db_session()):
        result = await upload._upload_source_override(
            session, add_form, safe.ProjectKey("test"), safe.VersionKey("1.0.0")
        )
    assert result == expected


def _session_with_repositories(repositories: set[str]) -> mock.AsyncMock:
    session = mock.AsyncMock()
    session.release.return_value.project.github_repositories = repositories
    return session


def _mock_db_session():
    cm = mock.AsyncMock()
    cm.__aenter__.return_value = mock.AsyncMock()
    return mock.MagicMock(return_value=cm)


def _mock_storage_write(creation_error, number_of_files, was_quarantined):
    wacp = mock.AsyncMock()
    wacp.release.upload_files = mock.AsyncMock(
        return_value=(creation_error, number_of_files, was_quarantined),
    )
    write = mock.AsyncMock()
    write.as_project_committee_participant = mock.AsyncMock(return_value=wacp)

    cm = mock.AsyncMock()
    cm.__aenter__.return_value = write

    return mock.MagicMock(return_value=cm)
