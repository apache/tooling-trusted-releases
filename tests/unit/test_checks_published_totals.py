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

import collections
import datetime
import types
import unittest.mock as mock

import pytest

import atr.db.interaction as interaction
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage.datatypes as datatypes
import atr.storage.readers.checks as checks

_ARCHIVE = "apache-test-1.0-source.tar.gz"
_NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
_REVISION = safe.RevisionNumber("00002")


async def test_published_totals_apply_ignores_and_keep_to_the_attested_files(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = [
        interaction.CheckCount(_ARCHIVE, "license", sql.CheckResultStatus.NOTE, False, 40),
        interaction.CheckCount(_ARCHIVE, "license", sql.CheckResultStatus.NOTE, True, 8),
        interaction.CheckCount(_ARCHIVE, "paths", sql.CheckResultStatus.BLOCKER, False, 1),
        # The ignorable statuses come through the results instead, so this mustn't be counted twice
        interaction.CheckCount(_ARCHIVE, "rat", sql.CheckResultStatus.CONCERN, True, 2),
        # A file that was dropped before the last checked revision
        interaction.CheckCount("removed.zip", "license", sql.CheckResultStatus.NOTE, False, 5),
    ]
    results = [
        _result(sql.CheckResultStatus.CONCERN, _ARCHIVE, "kept"),
        _result(sql.CheckResultStatus.CONCERN, _ARCHIVE, "ignored"),
        _result(sql.CheckResultStatus.SUGGESTION, _ARCHIVE, "kept"),
        _result(sql.CheckResultStatus.SUGGESTION, "removed.zip", "kept"),
    ]
    tally_for = mock.AsyncMock(return_value=interaction.ChecksTally(counts, results))
    monkeypatch.setattr(checks.interaction, "checks_tally_for", tally_for)
    _attest(monkeypatch, revision=_REVISION, paths={_ARCHIVE: "blake3:a"})
    reader = _reader()
    release = _release("test-1.0")

    totals = await reader.published_totals([release])

    tally_for.assert_awaited_once_with(
        release, _REVISION, statuses=sql.CHECK_RESULT_IGNORABLE_STATUSES, caller_data=mock.ANY
    )
    assert totals == {
        "test-1.0": datatypes.PublishedChecks(
            collections.Counter(
                {
                    sql.CheckResultStatus.NOTE: 48,
                    sql.CheckResultStatus.BLOCKER: 1,
                    sql.CheckResultStatus.CONCERN: 1,
                    sql.CheckResultStatus.SUGGESTION: 1,
                }
            )
        )
    }


async def test_published_totals_leave_out_a_release_that_was_never_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    tally_for = mock.AsyncMock()
    monkeypatch.setattr(checks.interaction, "checks_tally_for", tally_for)
    _attest(monkeypatch, revision=None, paths={})

    totals = await _reader().published_totals([_release("test-1.0")])

    assert totals == {}
    tally_for.assert_not_awaited()


async def test_a_release_checked_on_dist_is_counted_and_dated(monkeypatch: pytest.MonkeyPatch) -> None:
    later = _NOW + datetime.timedelta(minutes=5)
    results = [
        _result(sql.CheckResultStatus.NOTE, _ARCHIVE, "kept", revision_number=None),
        _result(sql.CheckResultStatus.CONCERN, _ARCHIVE, "kept", revision_number=None, created=later),
        _result(sql.CheckResultStatus.CONCERN, _ARCHIVE, "ignored", revision_number=None),
    ]
    _attest(monkeypatch, revision=None, paths={})

    totals = await _reader(results).published_totals([_release("test-1.0")])

    assert totals == {
        "test-1.0": datatypes.PublishedChecks(
            collections.Counter({sql.CheckResultStatus.NOTE: 1, sql.CheckResultStatus.CONCERN: 1}), checked=later
        )
    }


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
    status: sql.CheckResultStatus,
    primary_rel_path: str,
    message: str,
    revision_number: str | None = "00002",
    created: datetime.datetime = _NOW,
) -> sql.CheckResult:
    return sql.CheckResult(
        id=0,
        release_key="test-1.0",
        revision_number=revision_number,
        checker="atr.tasks.checks.rat.check",
        primary_rel_path=primary_rel_path,
        created=created,
        status=status,
        message=message,
        data=None,
    )
