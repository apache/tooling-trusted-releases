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
import types
import unittest.mock as mock

import pytest

import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage.readers.checks as checks

_ARCHIVE = "apache-test-1.0-source.tar.gz"
_NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
_REVISION = safe.RevisionNumber("00002")


async def test_results_from_dist_stand_in_for_a_release_with_no_checked_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept = _result(_ARCHIVE, "kept", revision_number=None)
    _attest(monkeypatch, revision=None, paths={})

    reader = _reader([kept, _result(_ARCHIVE, "ignored", revision_number=None)])

    assert await reader.published_results(_release("test-1.0")) == [kept]


async def test_results_from_the_last_checked_revision_keep_to_its_files_and_leave_out_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept, whole_release = _result(_ARCHIVE, "kept"), _result(None, "kept")
    member = _result(_ARCHIVE, "kept", member_rel_path="src/a.py")
    worse = _result(_ARCHIVE, "kept", member_rel_path="src/b.py", status=sql.CheckResultStatus.EXCEPTION)
    results = [kept, whole_release, _result(_ARCHIVE, "ignored"), _result("removed.zip", "kept")]
    checks_for = mock.AsyncMock(side_effect=[results, [member, worse]])
    monkeypatch.setattr(checks.interaction, "checks_for", checks_for)
    _attest(monkeypatch, revision=_REVISION, paths={_ARCHIVE: "blake3:a"})
    release = _release("test-1.0")

    assert await _reader().published_results(release) == [whole_release, kept, worse, member]
    assert checks_for.await_args_list == [
        mock.call(release, _REVISION, member=False, caller_data=mock.ANY),
        mock.call(release, _REVISION, member=True, statuses=checks.MEMBER_STATUSES, caller_data=mock.ANY),
    ]
    checks_for.side_effect = [[_result(_ARCHIVE, "ignored")], []]
    assert await _reader([_result(_ARCHIVE, "kept", revision_number=None)]).published_results(release) == []


def _attest(monkeypatch: pytest.MonkeyPatch, *, revision: safe.RevisionNumber | None, paths: dict[str, str]) -> None:
    monkeypatch.setattr(checks.attestable, "latest_checked_revision_number", mock.AsyncMock(return_value=revision))
    monkeypatch.setattr(checks.attestable, "load", mock.AsyncMock(return_value=object()))
    monkeypatch.setattr(checks.attestable, "path_hashes", lambda _attested: paths)


def _reader(dist_results: list[sql.CheckResult] | None = None) -> checks.GeneralPublic:
    # dist_results are what the database holds without a revision, from checking files on dist
    read = types.SimpleNamespace(authorisation=types.SimpleNamespace(asf_uid=None))
    data = mock.MagicMock()
    data.check_result.return_value.all = mock.AsyncMock(return_value=dist_results or [])
    reader = checks.GeneralPublic(read, None, data)

    async def ignores_matcher(_project_key: safe.ProjectKey):
        return lambda result: result.message == "ignored"

    reader.ignores_matcher = ignores_matcher
    return reader


def _release(key: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        key=key, safe_project_key=safe.ProjectKey("test"), safe_version_key=safe.VersionKey("1.0")
    )


def _result(
    primary_rel_path: str | None,
    message: str,
    revision_number: str | None = "00002",
    member_rel_path: str | None = None,
    status: sql.CheckResultStatus = sql.CheckResultStatus.CONCERN,
) -> sql.CheckResult:
    return sql.CheckResult(
        id=0,
        release_key="test-1.0",
        revision_number=revision_number,
        checker="atr.tasks.checks.rat.check",
        primary_rel_path=primary_rel_path,
        member_rel_path=member_rel_path,
        created=_NOW,
        status=status,
        message=message,
        data=None,
    )
