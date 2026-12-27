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
import collections.abc
import contextlib
import datetime
import unittest.mock as mock

import pytest

import atr.db.interaction as interaction
import atr.get.checks as checks
import atr.htm as htm
import atr.models.safe as safe
import atr.models.sql as sql


async def test_compute_stats_counts_by_status_before_and_after(monkeypatch: pytest.MonkeyPatch) -> None:
    path = safe.RelPath("apache-test-1.0-source.tar.gz")
    counts = [
        _make_count(str(path), sql.CheckResultStatus.NOTE, False),
        _make_count(str(path), sql.CheckResultStatus.SUGGESTION, False),
        _make_count(str(path), sql.CheckResultStatus.CONCERN, False),
        _make_count(str(path), sql.CheckResultStatus.BLOCKER, True),
        _make_count(str(path), sql.CheckResultStatus.EXCEPTION, True),
    ]
    ignorable = [
        _make_check_result(sql.CheckResultStatus.SUGGESTION, "Warning", str(path)),
        _make_check_result(sql.CheckResultStatus.CONCERN, "Failure", str(path)),
        _make_check_result(sql.CheckResultStatus.EXCEPTION, "Exception", str(path), "apache-test-1.0/build.xml"),
    ]
    tally = interaction.ChecksTally(counts, ignorable)
    release = mock.MagicMock()
    revision = safe.RevisionNumber("00001")
    tally_for = mock.AsyncMock(return_value=tally)

    monkeypatch.setattr(checks.db, "session", _mock_db_session)
    monkeypatch.setattr(checks.interaction, "checks_tally_for", tally_for)

    per_file, totals = await checks._compute_stats(release, [path], _match_ignore, revision)
    stats = per_file[path]

    tally_for.assert_awaited_once_with(
        release, revision, statuses=sql.CHECK_RESULT_IGNORABLE_STATUSES, caller_data=mock.ANY
    )

    assert stats.file_before == collections.Counter(
        {
            sql.CheckResultStatus.NOTE: 1,
            sql.CheckResultStatus.SUGGESTION: 1,
            sql.CheckResultStatus.CONCERN: 1,
        }
    )
    assert stats.file_after == collections.Counter(
        {
            sql.CheckResultStatus.NOTE: 1,
            sql.CheckResultStatus.CONCERN: 1,
        }
    )
    assert stats.member_before == collections.Counter(
        {
            sql.CheckResultStatus.BLOCKER: 1,
            sql.CheckResultStatus.EXCEPTION: 1,
        }
    )
    assert stats.member_after == collections.Counter({sql.CheckResultStatus.BLOCKER: 1})
    assert totals.file_before == stats.file_before
    assert totals.file_after == stats.file_after
    assert totals.member_before == stats.member_before
    assert totals.member_after == stats.member_after
    assert totals.total_before(sql.CheckResultStatus.EXCEPTION) == 1
    assert totals.total_after(sql.CheckResultStatus.EXCEPTION) == 0


@pytest.mark.parametrize("primary_rel_path", [None, ""])
async def test_compute_stats_includes_release_level_checks_in_totals(
    monkeypatch: pytest.MonkeyPatch, primary_rel_path: str | None
) -> None:
    path = safe.RelPath("apache-test-1.0-source.tar.gz")
    counts = [
        _make_count(str(path), sql.CheckResultStatus.NOTE, False),
        _make_count("unknown.txt", sql.CheckResultStatus.NOTE, False),
        _make_count(primary_rel_path, sql.CheckResultStatus.NOTE, False),
        _make_count(primary_rel_path, sql.CheckResultStatus.CONCERN, False),
        _make_count(primary_rel_path, sql.CheckResultStatus.SUGGESTION, False),
    ]
    ignorable = [
        _make_check_result(sql.CheckResultStatus.CONCERN, "Failure", primary_rel_path),
        _make_check_result(sql.CheckResultStatus.SUGGESTION, "Warning", primary_rel_path),
    ]
    tally = interaction.ChecksTally(counts, ignorable)
    monkeypatch.setattr(checks.db, "session", _mock_db_session)
    monkeypatch.setattr(checks.interaction, "checks_tally_for", mock.AsyncMock(return_value=tally))

    per_file, totals = await checks._compute_stats(
        mock.MagicMock(), [path], _match_ignore, safe.RevisionNumber("00001")
    )

    assert set(per_file) == {path}
    assert (
        per_file[path].file_before == per_file[path].file_after == collections.Counter({sql.CheckResultStatus.NOTE: 1})
    )
    assert totals.total_before(sql.CheckResultStatus.NOTE) == totals.total_after(sql.CheckResultStatus.NOTE) == 2
    assert totals.total_before(sql.CheckResultStatus.CONCERN) == totals.total_after(sql.CheckResultStatus.CONCERN) == 1
    assert totals.total_before(sql.CheckResultStatus.SUGGESTION) == 1
    assert totals.total_after(sql.CheckResultStatus.SUGGESTION) == 0


def test_render_summary_reports_release_level_concerns_when_files_have_only_notes() -> None:
    path = safe.RelPath("apache-test-1.0-source.tar.gz")
    stats = checks._file_stats_empty()
    stats.file_after[sql.CheckResultStatus.NOTE] = 1
    totals = checks._file_stats_empty()
    totals.file_after.update(stats.file_after)
    totals.file_after[sql.CheckResultStatus.CONCERN] = 1
    page = htm.Block()

    checks._render_summary(page, totals, [path], {path: stats})

    html = str(page.collect())
    assert "1 file has only notes, no files have concerns." in html
    assert "Release-level checks reported 1 concern." in html
    assert "1 concern</span>" in html


def _make_check_result(
    status: sql.CheckResultStatus,
    message: str,
    primary_rel_path: str | None,
    member_rel_path: str | None = None,
) -> sql.CheckResult:
    return sql.CheckResult(
        id=0,
        release_key="test-1.0",
        revision_number="00001",
        checker="atr.tasks.checks.paths.check_errors",
        checker_version="3",
        primary_rel_path=primary_rel_path,
        member_rel_path=member_rel_path,
        created=datetime.datetime.now(datetime.UTC),
        status=status,
        message=message,
        data={},
        inputs_hash=None,
    )


def _make_count(primary_rel_path: str | None, status: sql.CheckResultStatus, member: bool) -> interaction.CheckCount:
    return interaction.CheckCount(primary_rel_path, "atr.tasks.checks.paths.check_errors", status, member, 1)


def _match_ignore(check_result: sql.CheckResult) -> bool:
    return check_result.status in (
        sql.CheckResultStatus.NOTE,
        sql.CheckResultStatus.SUGGESTION,
        sql.CheckResultStatus.EXCEPTION,
    )


@contextlib.asynccontextmanager
async def _mock_db_session() -> collections.abc.AsyncGenerator[mock.MagicMock]:
    yield mock.MagicMock()
