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
import shlex
import tarfile
import types
import unittest.mock as mock

import pytest

import atr.models.checkdata as checkdata
import atr.models.safe as safe
import atr.models.sql as sql
import atr.rat_excludes as rat_excludes
import atr.tasks.checks as checks
import atr.tasks.checks.rat as rat
import atr.tasks.task as task
import tests.unit.recorders as recorders

# Archive WITHOUT .rat-excludes
# (It still uses the old, now removed, rat-excludes.txt convention)
TEST_ARCHIVE = pathlib.Path(__file__).parent.parent / "e2e" / "test_files" / "apache-test-0.2.tar.gz"

# Archive WITH .rat-excludes
TEST_ARCHIVE_WITH_RAT_EXCLUDES = (
    pathlib.Path(__file__).parent.parent.parent / "playwright" / "apache-test-0.2" / "apache-test-0.2.tar.gz"
)


@pytest.fixture
def rat_available() -> tuple[bool, bool]:
    # TODO: Make this work properly in CI
    java_ok = rat._synchronous_check_java_installed() is None
    _, jar_error = rat._synchronous_check_jar_exists(rat._CONFIG.APACHE_RAT_JAR_PATH)
    jar_ok = jar_error is None
    return (java_ok, jar_ok)


@pytest.mark.parametrize(
    ("excludes_source", "errors", "expected"),
    [
        ("archive", [], [("**/*.py in root/.rat-excludes", ["root/src/a.py"])]),
        ("policy", [], [("**/*.py in the RAT excludes in the release policy", ["other/b.py", "root/src/a.py"])]),
        ("url", [], [("**/*.py in the RAT excludes URL in the release policy", ["other/b.py", "root/src/a.py"])]),
        ("none", [], []),
        ("policy", ["RAT did not run"], []),
    ],
)
def test_broad_exclude_findings_use_the_excludes_rat_was_given(
    tmp_path: pathlib.Path, excludes_source: str, errors: list[str], expected: list[tuple[str, list[str]]]
) -> None:
    code = "def main():\n" + ("    print('hello')\n" * 20)
    files = {"root/.rat-excludes": "# ours\n**/*.py\n", "root/src/a.py": code, "other/b.py": code}
    for rel_path, content in files.items():
        (tmp_path / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel_path).write_text(content)
    result = checkdata.Rat(excludes_source=excludes_source, directory="root", errors=errors)
    url_excludes = rat._UrlExcludes(url="https://example.invalid/excludes", content=b"**/*.py\n")

    found = rat._broad_exclude_findings(safe.StatePath(tmp_path), result, ["**/*.py"], url_excludes)

    assert [(f"{each.data['pattern']} in {each.data['set_in']}", each.data["files"]) for each in found] == expected
    assert all((each.data["excludes_source"], each.data["directory"]) == (excludes_source, "root") for each in found)


def test_check_includes_command(rat_available: tuple[bool, bool], tmp_path: pathlib.Path):
    _skip_if_unavailable(rat_available)
    cache_dir = _extract_test_archive(tmp_path, TEST_ARCHIVE)
    result = rat._synchronous(str(cache_dir), [])
    command = _command_args(result.command)
    assert len(command) > 0
    assert "java" in command
    assert "-jar" in command
    assert "--" in command
    assert "." in command
    assert result.directory == "."


def test_check_includes_excludes_source_none(rat_available: tuple[bool, bool], tmp_path: pathlib.Path):
    _skip_if_unavailable(rat_available)
    cache_dir = _extract_test_archive(tmp_path, TEST_ARCHIVE)
    result = rat._synchronous(str(cache_dir), [])
    assert result.excludes_source == "none"


def test_check_includes_excludes_source_policy(rat_available: tuple[bool, bool], tmp_path: pathlib.Path):
    _skip_if_unavailable(rat_available)
    cache_dir = _extract_test_archive(tmp_path, TEST_ARCHIVE)
    result = rat._synchronous(str(cache_dir), ["*.py"])
    assert result.excludes_source == "policy"


@pytest.mark.asyncio
async def test_check_raises_retryable_for_tooling_errors(tmp_path: pathlib.Path) -> None:
    recorder, args = await _rat_check_args(tmp_path, "apache-example-1.2.3-source.tar.gz")
    project = types.SimpleNamespace(
        policy_license_check_mode=sql.LicenseCheckMode.RAT,
        policy_source_excludes_rat=[],
        policy_rat_excludes_url="",
    )
    result = checkdata.Rat(
        valid=False,
        message="Apache RAT process failed with code 1",
        errors=["simulated tooling failure"],
    )

    with (
        mock.patch.object(checks, "resolve_archive_dir", new=mock.AsyncMock(return_value=safe.StatePath(tmp_path))),
        mock.patch.object(recorder, "settings", new=mock.AsyncMock(return_value=project)),
        mock.patch.object(rat, "_synchronous", new=mock.Mock(return_value=result)),
    ):
        with pytest.raises(task.CheckRetryableError, match="Apache RAT process failed"):
            await rat.check(args)

    assert recorder.messages == []


async def test_check_records_concern_for_structural_errors(tmp_path: pathlib.Path) -> None:
    recorder, args = await _rat_check_args(tmp_path, "apache-example-1.2.3-source.tar.gz")
    project = types.SimpleNamespace(
        policy_license_check_mode=sql.LicenseCheckMode.RAT,
        policy_source_excludes_rat=[],
        policy_rat_excludes_url="",
    )
    result = checkdata.Rat(
        valid=False,
        message="Multiple .rat-excludes files not allowed (found 2)",
        errors=["Found 2 .rat-excludes files"],
        structural=True,
    )

    with (
        mock.patch.object(checks, "resolve_archive_dir", new=mock.AsyncMock(return_value=safe.StatePath(tmp_path))),
        mock.patch.object(recorder, "settings", new=mock.AsyncMock(return_value=project)),
        mock.patch.object(rat, "_synchronous", new=mock.Mock(return_value=result)),
    ):
        await rat.check(args)

    statuses = [status for status, _, _ in recorder.messages]

    assert statuses == [sql.CheckResultStatus.CONCERN.value]
    assert any("Multiple .rat-excludes files" in message for _, message, _ in recorder.messages)


@pytest.mark.asyncio
async def test_check_routes_member_failures_to_concern_and_rollup_to_note(tmp_path: pathlib.Path) -> None:
    recorder, args = await _rat_check_args(tmp_path, "apache-example-1.2.3-source.tar.gz")
    project = types.SimpleNamespace(
        policy_license_check_mode=sql.LicenseCheckMode.RAT,
        policy_source_excludes_rat=[],
        policy_rat_excludes_url="",
    )
    result = checkdata.Rat(
        valid=False,
        message="Found 1 file with unapproved licenses",
        errors=[],
        unapproved_files=[checkdata.RatFileEntry(name="x.java", license="GPL")],
    )

    with (
        mock.patch.object(checks, "resolve_archive_dir", new=mock.AsyncMock(return_value=safe.StatePath(tmp_path))),
        mock.patch.object(recorder, "settings", new=mock.AsyncMock(return_value=project)),
        mock.patch.object(rat, "_synchronous", new=mock.Mock(return_value=result)),
    ):
        await rat.check(args)

    statuses = [status for status, _, _ in recorder.messages]
    concerns = [message for status, message, _ in recorder.messages if status == sql.CheckResultStatus.CONCERN.value]
    notes = [message for status, message, _ in recorder.messages if status == sql.CheckResultStatus.NOTE.value]

    assert statuses == [sql.CheckResultStatus.CONCERN.value, sql.CheckResultStatus.NOTE.value]
    assert "Unapproved license" in concerns
    assert "Found 1 file with unapproved licenses" in notes


async def test_check_uses_revision_policy_snapshot(tmp_path: pathlib.Path) -> None:
    recorder, args = await _rat_check_args(tmp_path, "apache-example-1.2.3-source.tar.gz")
    project = types.SimpleNamespace(
        policy_license_check_mode=sql.LicenseCheckMode.RAT, policy_source_excludes_rat=["*.py"]
    )
    snapshot = types.SimpleNamespace(policy={"source_excludes_rat": ["*.txt"]})
    synchronous = mock.Mock(return_value=checkdata.Rat(valid=True, message="All files have approved licenses"))

    with (
        mock.patch.object(checks, "resolve_archive_dir", new=mock.AsyncMock(return_value=safe.StatePath(tmp_path))),
        mock.patch.object(recorder, "settings", new=mock.AsyncMock(return_value=project)),
        mock.patch.object(rat.attestable, "load", new=mock.AsyncMock(return_value=snapshot)),
        mock.patch.object(rat, "_synchronous", new=synchronous),
    ):
        await rat.check(args)

    assert synchronous.call_args.kwargs["policy_excludes"] == ["*.txt"]


def test_excludes_archive_ignores_policy_when_file_exists(rat_available: tuple[bool, bool], tmp_path: pathlib.Path):
    """When archive has .rat-excludes, ignore policy patterns even if provided."""
    _skip_if_unavailable(rat_available)
    cache_dir = _extract_test_archive(tmp_path, TEST_ARCHIVE_WITH_RAT_EXCLUDES)
    result = rat._synchronous(str(cache_dir), ["*.py", "*.txt"])
    assert result.excludes_source == "archive"
    # Should NOT use the RAT policy file
    command = _command_args(result.command)
    assert rat._POLICY_EXCLUDES_FILENAME not in command


def test_excludes_archive_uses_rat_excludes_file(rat_available: tuple[bool, bool], tmp_path: pathlib.Path):
    """When archive has .rat-excludes, use it and set source to archive."""
    _skip_if_unavailable(rat_available)
    cache_dir = _extract_test_archive(tmp_path, TEST_ARCHIVE_WITH_RAT_EXCLUDES)
    result = rat._synchronous(str(cache_dir), [])
    assert result.excludes_source == "archive"
    command = _command_args(result.command)
    assert "--input-exclude-file" in command
    # Should use the RAT excludes file, not the RAT policy file
    idx = command.index("--input-exclude-file")
    assert command[idx + 1] == rat._RAT_EXCLUDES_FILENAME
    assert result.directory == "apache-test-0.2"


def test_excludes_none_has_no_exclude_file(rat_available: tuple[bool, bool], tmp_path: pathlib.Path):
    """When neither archive nor policy, no exclude file should be used."""
    _skip_if_unavailable(rat_available)
    cache_dir = _extract_test_archive(tmp_path, TEST_ARCHIVE)
    result = rat._synchronous(str(cache_dir), [])
    assert result.excludes_source == "none"
    command = _command_args(result.command)
    assert "--input-exclude-file" not in command
    # Should have neither excludes file in command
    assert rat._RAT_EXCLUDES_FILENAME not in command
    assert rat._POLICY_EXCLUDES_FILENAME not in command


def test_excludes_policy_uses_atr_rat_excludes(rat_available: tuple[bool, bool], tmp_path: pathlib.Path):
    """When no archive .rat-excludes but policy exists, use policy file."""
    _skip_if_unavailable(rat_available)
    cache_dir = _extract_test_archive(tmp_path, TEST_ARCHIVE)
    # The second argument to rat._synchronous is a list of exclusions from policy
    result = rat._synchronous(str(cache_dir), ["*.py"])
    assert result.excludes_source == "policy"
    command = _command_args(result.command)
    assert "--input-exclude-file" in command
    # Should use the RAT policy file, not the RAT excludes file
    idx = command.index("--input-exclude-file")
    assert command[idx + 1] == rat._POLICY_EXCLUDES_FILENAME
    # Should therefore NOT have the RAT excludes file in the command
    assert rat._RAT_EXCLUDES_FILENAME not in command


def test_excludes_url_written_and_preferred_over_policy(tmp_path: pathlib.Path):
    """A fetched URL beats the hand-typed policy excludes and is written to the scratch file."""
    archive_dir = tmp_path / "archive"
    scratch_dir = tmp_path / "scratch"
    archive_dir.mkdir()
    scratch_dir.mkdir()
    source, path = rat._synchronous_core_excludes_source(None, ["*.py"], b"*.txt\n", str(archive_dir), str(scratch_dir))
    assert source == "url"
    assert path is not None
    assert pathlib.Path(path).read_bytes() == b"*.txt\n"


def test_excludes_archive_preferred_over_url(tmp_path: pathlib.Path):
    """An archive .rat-excludes wins even when a URL was fetched."""
    archive_dir = tmp_path / "archive"
    scratch_dir = tmp_path / "scratch"
    archive_dir.mkdir()
    scratch_dir.mkdir()
    source, _ = rat._synchronous_core_excludes_source(
        ".rat-excludes", ["*.py"], b"*.txt\n", str(archive_dir), str(scratch_dir)
    )
    assert source == "archive"


@pytest.mark.asyncio
async def test_fetch_url_excludes_none_when_unset() -> None:
    assert await rat._fetch_url_excludes("") is None


@pytest.mark.asyncio
async def test_fetch_url_excludes_carries_content_on_success() -> None:
    with mock.patch.object(rat_excludes, "fetch", new=mock.AsyncMock(return_value=b"*.txt\n")):
        result = await rat._fetch_url_excludes("https://apache.org/.rat-excludes")
    assert result is not None
    assert result.content == b"*.txt\n"
    assert result.error is None
    assert result.transient is False


@pytest.mark.asyncio
async def test_fetch_url_excludes_none_when_body_empty() -> None:
    # An empty fetched file falls through to policy excludes rather than suppressing them
    with mock.patch.object(rat_excludes, "fetch", new=mock.AsyncMock(return_value=b"   \n")):
        assert await rat._fetch_url_excludes("https://apache.org/.rat-excludes") is None


@pytest.mark.asyncio
async def test_fetch_url_excludes_marks_transient_failure_for_retry() -> None:
    with mock.patch.object(rat_excludes, "fetch", new=mock.AsyncMock(side_effect=rat_excludes.TransientError("down"))):
        result = await rat._fetch_url_excludes("https://apache.org/.rat-excludes")
    assert result is not None
    assert result.transient is True
    assert result.content is None


@pytest.mark.asyncio
async def test_fetch_url_excludes_records_unavailable_failure() -> None:
    with mock.patch.object(rat_excludes, "fetch", new=mock.AsyncMock(side_effect=rat_excludes.UnavailableError("404"))):
        result = await rat._fetch_url_excludes("https://apache.org/.rat-excludes")
    assert result is not None
    assert result.transient is False
    assert result.error == "404"


def test_parse_output_prefers_approved_license(tmp_path: pathlib.Path):
    report = tmp_path / "report.xml"
    report.write_text(
        '<rat-report><version version="0.18"/><resource name="/a.py" type="STANDARD">'
        '<license approval="false" id="GPL3" name="GNU General Public License V3.0"/>'
        '<license approval="true" id="MIT" name="The MIT License"/>'
        "</resource></rat-report>"
    )
    assert rat._synchronous_core_parse_output(str(report), str(tmp_path)).valid


def test_parse_output_records_rat_version(tmp_path: pathlib.Path):
    report = tmp_path / "report.xml"
    report.write_text('<rat-report><version version="0.18"/></rat-report>')
    assert rat._synchronous_core_parse_output(str(report), str(tmp_path)).version == "0.18"


def test_parse_output_rejects_unexpected_structure(tmp_path: pathlib.Path):
    report = tmp_path / "report.xml"
    report.write_text("<html/>")
    assert rat._synchronous_core_parse_output(str(report), str(tmp_path)).errors


def test_sanitise_command_replaces_absolute_paths():
    command = [
        "java",
        "-jar",
        "/opt/tools/apache-rat-0.18.jar",
        "--output-file",
        "/fake/path/rat_verify_abc123/rat-report.xml",
        "--input-exclude",
        ".rat-excludes",
        "--input-exclude",
        "/fake/rat_scratch_abc/.atr-policy-rat-excludes",
        "--input-exclude-file",
        "/fake/rat_scratch_abc/.atr-policy-rat-excludes",
        "--",
        ".",
    ]
    result = rat._sanitise_command_for_storage(command)
    assert result[2] == "apache-rat-0.18.jar"
    assert result[4] == "rat-report.xml"
    assert result[6] == ".rat-excludes"
    assert result[8] == ".atr-policy-rat-excludes"
    assert result[10] == ".atr-policy-rat-excludes"


def _command_args(command: str) -> list[str]:
    return shlex.split(command)


def _extract_test_archive(tmp_path: pathlib.Path, archive: pathlib.Path) -> pathlib.Path:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    with tarfile.open(archive) as tf:
        tf.extractall(cache_dir, filter="data")
    return cache_dir


async def _rat_check_args(
    tmp_path: pathlib.Path, archive_filename: str
) -> tuple[recorders.RecorderStub, checks.FunctionArguments]:
    temp_dir = safe.StatePath(tmp_path)
    archive_path = temp_dir / archive_filename
    recorder = recorders.RecorderStub(archive_path, "tests.unit.test_checks_rat")
    args = checks.FunctionArguments(
        recorder=recorders.get_recorder(recorder),
        asf_uid="",
        project_key=safe.ProjectKey("test"),
        version_key=safe.VersionKey("test"),
        revision_number=safe.RevisionNumber("00001"),
        primary_rel_path=safe.RelPath(archive_filename),
        extra_args={},
    )
    return recorder, args


def _skip_if_unavailable(rat_available: tuple[bool, bool]) -> None:
    java_ok, jar_ok = rat_available
    if not java_ok:
        pytest.skip("Java not available")
    if not jar_ok:
        pytest.skip("RAT JAR not available")
