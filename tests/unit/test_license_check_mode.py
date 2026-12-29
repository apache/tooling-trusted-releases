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

import pathlib
import types
import unittest.mock as mock

import pytest

import atr.attestable as attestable
import atr.models.safe as safe
import atr.models.sql as sql
import atr.tasks.checks as checks
import atr.tasks.checks.license as license
import atr.tasks.checks.rat as rat
import tests.unit.recorders as recorders


@pytest.mark.parametrize(
    ("is_source", "mode", "expected"),
    [
        (True, sql.LicenseCheckMode.RAT, ["files", "rat"]),
        (True, sql.LicenseCheckMode.LIGHTWEIGHT, ["files", "headers"]),
        (True, sql.LicenseCheckMode.PRE_CHECKED, ["files"]),
        (False, sql.LicenseCheckMode.RAT, ["files", "headers"]),
        (False, sql.LicenseCheckMode.PRE_CHECKED, ["files", "headers"]),
    ],
)
async def test_mode_selects_the_checks_that_run(
    is_source: bool,
    mode: sql.LicenseCheckMode,
    expected: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    recorder = recorders.RecorderStub(safe.StatePath(tmp_path) / "example.tar.gz", "tests.unit.test_license_check_mode")
    settings = types.SimpleNamespace(policy_license_check_mode=mode, policy_source_excludes_lightweight=[])
    monkeypatch.setattr(recorder, "primary_path_is_source", mock.AsyncMock(return_value=is_source))
    monkeypatch.setattr(recorder, "settings", mock.AsyncMock(return_value=settings))
    monkeypatch.setattr(checks, "resolve_archive_dir", mock.AsyncMock(return_value=safe.StatePath(tmp_path)))
    monkeypatch.setattr(attestable, "load", mock.AsyncMock(return_value=None))
    files = mock.Mock(return_value=[])
    headers = mock.AsyncMock()
    rat_core = mock.AsyncMock()
    monkeypatch.setattr(license, "_files_check_core_logic", files)
    monkeypatch.setattr(license, "_headers_core", headers)
    monkeypatch.setattr(rat, "_check_core", rat_core)
    args = checks.FunctionArguments(
        recorder=recorders.get_recorder(recorder),
        asf_uid="",
        project_key=safe.ProjectKey("test"),
        version_key=safe.VersionKey("test"),
        revision_number=safe.RevisionNumber("00001"),
        primary_rel_path=safe.RelPath("example.tar.gz"),
        extra_args={},
    )

    for check in (license.files, license.headers, rat.check):
        await check(args)

    ran = {"files": files.call_count, "headers": headers.await_count, "rat": rat_core.await_count}
    assert [name for name, count in ran.items() if count] == expected
