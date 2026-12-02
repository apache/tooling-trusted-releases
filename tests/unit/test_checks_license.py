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
import tarfile

import pytest

import atr.constants as constants
import atr.models.safe as safe
import atr.models.sql as sql
import atr.tasks.checks.license as license
import atr.tasks.task as task

TEST_ARCHIVE = pathlib.Path(__file__).parent.parent / "e2e" / "test_files" / "apache-test-0.2.tar.gz"
TEST_ARCHIVE_BASENAME: str = TEST_ARCHIVE.name

NOTICE_VALID: str = (
    "Apache Test\n"
    "Copyright 2024 The Apache Software Foundation\n"
    "\n"
    "This product includes software developed at\n"
    "The Apache Software Foundation (http://www.apache.org/).\n"
)

PEKKO_HEADER: bytes = b"""/*
 * Licensed to the Apache Software Foundation (ASF) under one or more
 * license agreements; and to You under the Apache License, version 2.0:
 *
 *   https://www.apache.org/licenses/LICENSE-2.0
 *
 * This file is part of the Apache Pekko project, which was derived from Akka.
 */

/*
 * Copyright (C) 2014-2022 Lightbend Inc. <https://www.lightbend.com>
 */

package org.apache.pekko.example
"""

SPDX_HEADER: tuple[bytes, ...] = (
    b"SPDX-License-Identifier: Apache-2.0",
    b"SPDX-FileCopyrightText: See the NOTICE file distributed with this work"
    b" for additional information regarding copyright ownership",
    b"SPDX-FileContributor: Licensed to the Apache Software Foundation (ASF)"
    b" under one or more contributor license agreements",
)


def test_files_binary_license_notice_in_subdir(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    meta_inf = root / "META-INF"
    meta_inf.path.mkdir()
    (meta_inf / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (meta_inf / "NOTICE").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=True))
    artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
    assert all(r.status == sql.CheckResultStatus.NOTE for r in artifact_results)


def test_files_binary_license_txt_notice_txt_nested(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    nested = root / "lib" / "inner"
    nested.path.mkdir(parents=True)
    (nested / "LICENSE.txt").path.write_text(constants.APACHE_LICENSE_2_0)
    (nested / "NOTICE.txt").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=True))
    artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
    assert all(r.status == sql.CheckResultStatus.NOTE for r in artifact_results)


def test_files_binary_missing_license(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "NOTICE").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=True))
    blockers = [
        r for r in results if isinstance(r, license.ArtifactResult) and (r.status == sql.CheckResultStatus.BLOCKER)
    ]
    assert any("LICENSE" in r.message for r in blockers)


def test_files_binary_missing_notice(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=True))
    blockers = [
        r for r in results if isinstance(r, license.ArtifactResult) and (r.status == sql.CheckResultStatus.BLOCKER)
    ]
    assert any("NOTICE" in r.message for r in blockers)


def test_files_binary_multiple_license_no_failure(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "NOTICE").path.write_text(NOTICE_VALID)
    meta_inf = root / "META-INF"
    meta_inf.path.mkdir()
    (meta_inf / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (meta_inf / "NOTICE").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=True))
    artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
    assert all(r.status == sql.CheckResultStatus.NOTE for r in artifact_results)


def test_files_license_accepts_https_urls(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    license_text = constants.APACHE_LICENSE_2_0.replace(
        "http://www.apache.org/licenses/", "https://www.apache.org/licenses/"
    )
    (root / "LICENSE").path.write_text(license_text)
    (root / "NOTICE").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=False))
    artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
    assert all(r.status == sql.CheckResultStatus.NOTE for r in artifact_results)


def test_files_missing_cache_dir():
    with pytest.raises(task.CheckRetryableError, match="Cache directory is not available"):
        list(
            license._files_check_core_logic(
                safe.StatePath(pathlib.Path("/nonexistent")), is_podling=False, is_binary=False
            )
        )


def test_headers_member_error_escapes_for_non_io_failures(tmp_path, monkeypatch):
    source_path = tmp_path / "example.py"
    source_path.write_text("print()\n")

    def broken_validate(content: bytes, filename: str, extra_headers: tuple[bytes, ...]) -> tuple[bool, str | None]:
        raise ValueError("broken checker")

    monkeypatch.setattr(license, "headers_validate", broken_validate)
    with pytest.raises(ValueError, match="broken checker"):
        license._headers_check_core_logic_process_file(source_path, "example.py")


def test_headers_member_error_is_recorded_for_io_failures(tmp_path):
    source_path = tmp_path / "example.py"
    source_path.write_text("print()\n")
    source_path.chmod(0)

    result = license._headers_check_core_logic_process_file(source_path, "example.py")

    assert isinstance(result, license.MemberResult)
    assert result.status == sql.CheckResultStatus.EXCEPTION


def test_files_multiple_root_dirs(tmp_path):
    temp_dir = safe.StatePath(tmp_path)
    cache_dir = temp_dir / "cache"
    cache_dir.path.mkdir()
    (cache_dir / "root-a").path.mkdir()
    (cache_dir.path / ".github").mkdir()
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=False))
    assert len(results) >= 1
    assert results[0].status == sql.CheckResultStatus.CONCERN
    assert "root directory" in results[0].message.lower()


def test_files_no_root_dirs(tmp_path):
    temp_dir = safe.StatePath(tmp_path)
    cache_dir = temp_dir / "cache"
    cache_dir.path.mkdir()
    (cache_dir / "LICENSE").path.write_text("stray file")
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=False))
    assert len(results) >= 1
    assert results[0].status == sql.CheckResultStatus.CONCERN
    assert "0" in results[0].message


def test_files_podling_without_disclaimer(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "NOTICE").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=True, is_binary=False))
    assert any(isinstance(r, license.ArtifactResult) and (r.status == sql.CheckResultStatus.BLOCKER) for r in results)


def test_files_single_root_with_stray_top_level_file(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    root.path.mkdir(exist_ok=True)
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "NOTICE").path.write_text(NOTICE_VALID)
    (cache_dir / "stray.txt").path.write_text("ignored")
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=False))
    statuses = [r.status for r in results if isinstance(r, license.ArtifactResult)]
    assert sql.CheckResultStatus.NOTE in statuses


def test_files_single_root_with_unsafe_name(tmp_path):
    temp_dir = safe.StatePath(tmp_path)
    cache_dir = temp_dir / "cache"
    root = cache_dir.path / "apache test-0.2"
    root.mkdir(parents=True)
    (root / "LICENSE").write_text(constants.APACHE_LICENSE_2_0)
    (root / "NOTICE").write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=False))
    statuses = [r.status for r in results if isinstance(r, license.ArtifactResult)]
    assert statuses == [sql.CheckResultStatus.NOTE, sql.CheckResultStatus.NOTE]


def test_files_source_invalid_license_is_blocker(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text("not the Apache 2.0 license text\n")
    (root / "NOTICE").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=False))
    license_blockers = [
        r
        for r in results
        if (isinstance(r, license.ArtifactResult))
        and (r.status == sql.CheckResultStatus.BLOCKER)
        and ("LICENSE" in r.message)
        and ("invalid" in r.message)
    ]
    assert len(license_blockers) == 1


def test_files_source_nested_license_notice_ignored(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    meta_inf = root / "META-INF"
    meta_inf.path.mkdir()
    (meta_inf / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (meta_inf / "NOTICE").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=False))
    blockers = [
        r for r in results if isinstance(r, license.ArtifactResult) and (r.status == sql.CheckResultStatus.BLOCKER)
    ]
    assert any("LICENSE" in r.message for r in blockers)
    assert any("NOTICE" in r.message for r in blockers)


def test_files_source_txt_names_accepted(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE.txt").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "NOTICE.txt").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=False))
    artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
    assert [r.message for r in artifact_results] == ["LICENSE.txt is valid", "NOTICE.txt is valid"]
    assert all(r.status == sql.CheckResultStatus.NOTE for r in artifact_results)


def test_files_valid_license_and_notice(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "NOTICE").path.write_text(NOTICE_VALID)
    results = list(license._files_check_core_logic(cache_dir, is_podling=False, is_binary=False))
    artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
    assert all(r.status == sql.CheckResultStatus.NOTE for r in artifact_results)


def test_headers_check_archive_qualified_pattern_matches_only_matching_archive(tmp_path):
    cache_dir = _extract_test_archive(tmp_path)
    matching = f"/{TEST_ARCHIVE_BASENAME}/**/*.py"
    nonmatching = "/some-other-archive.tar.gz/**/*.py"
    baseline = _files_checked(list(license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, [], "none")))
    with_match = _files_checked(
        list(license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, [matching], "policy"))
    )
    with_nonmatch = _files_checked(
        list(license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, [nonmatching], "policy"))
    )
    assert baseline > 0
    assert with_match < baseline
    assert with_nonmatch == baseline


def test_headers_check_data_fields_match_model(tmp_path):
    cache_dir = _extract_test_archive(tmp_path)
    results = list(license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, [], "none"))
    artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
    final_result = artifact_results[-1]
    expected_fields = set(license.ArtifactData.model_fields.keys())
    actual_fields = set(final_result.data.keys())
    assert actual_fields == expected_fields


def test_headers_check_empty_source_files_skipped(tmp_path):
    temp_dir = safe.StatePath(tmp_path)
    cache_dir = temp_dir / "empty_cache"
    cache_dir.path.mkdir()
    root = cache_dir / "apache-test-0.2"
    root.path.mkdir()
    (root / "__init__.py").path.write_bytes(b"")
    (root / "blank.py").path.write_bytes(b"\n")
    results = list(license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, [], "none"))
    member_results = [r for r in results if isinstance(r, license.MemberResult)]
    assert member_results == []
    final_result = [r for r in results if isinstance(r, license.ArtifactResult)][-1]
    assert final_result.data["files_checked"] == 0
    assert final_result.data["files_skipped"] == 2


def test_headers_check_excludes_matching_files(tmp_path):
    cache_dir = _extract_test_archive(tmp_path)
    results_without_excludes = list(license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, [], "none"))
    results_with_excludes = list(
        license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, ["*.py"], "policy")
    )

    without_excludes = _files_checked(results_without_excludes)
    with_excludes = _files_checked(results_with_excludes)
    assert with_excludes < without_excludes


def test_headers_check_includes_excludes_source_none(tmp_path):
    cache_dir = _extract_test_archive(tmp_path)
    results = list(license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, [], "none"))
    artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
    assert len(artifact_results) > 0
    final_result = artifact_results[-1]
    assert final_result.data["excludes_source"] == "none"


def test_headers_check_includes_excludes_source_policy(tmp_path):
    cache_dir = _extract_test_archive(tmp_path)
    results = list(license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, [], "policy"))
    artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
    final_result = artifact_results[-1]
    assert final_result.data["excludes_source"] == "policy"


def test_headers_script_without_extension(tmp_path):
    source_path = tmp_path / "run"
    source_path.write_bytes(b"#!/bin/sh\n")
    result = license._headers_check_core_logic_process_file(source_path, "run")
    assert result.status == sql.CheckResultStatus.CONCERN


@pytest.mark.parametrize("padding, status", [(0, sql.CheckResultStatus.NOTE), (4096, sql.CheckResultStatus.CONCERN)])
def test_headers_spdx_file(tmp_path, padding, status):
    source_path = tmp_path / "example.py"
    source_path.write_bytes((b"\n" * padding) + b"\n".join(b"# " + line for line in SPDX_HEADER))
    result = license._headers_check_core_logic_process_file(source_path, "example.py")
    assert isinstance(result, license.MemberResult)
    assert result.status == status


@pytest.mark.parametrize(
    "prefix, suffix",
    [(b"", b""), (b"# ", b""), (b"// ", b""), (b" * ", b""), (b"/* ", b" */"), (b"<!-- ", b" -->"), (b"<# ", b" #>")],
)
def test_headers_validate_spdx(prefix, suffix):
    content = b"\n".join(prefix + line + suffix for line in SPDX_HEADER)
    assert license.headers_validate(content, "example.py") == (True, None)


def test_headers_validate_spdx_formatting():
    content = b"\r\n".join(reversed(SPDX_HEADER)).lower().replace(b" ", b"\t  ")
    assert license.headers_validate(content, "example.py") == (True, None)


@pytest.mark.parametrize(
    "old, new",
    [
        (b"Apache-2.0", b"Apache-2.0+"),
        (b"Apache-2.0", b"Apache-2.0 +"),
        (b"Apache-2.0", b"Apache-2.0."),
        (b"Apache-2.0", b"Apache-2.0/"),
        (b"Apache-2.0", b"Apache-2.00"),
        (b"Apache-2.0", b"Apache/2/0"),
        (b"Apache-2.0", b"Apache-2.0 OR MIT"),
        (b"Apache-2.0", b"Apache-2.0 WITH LLVM-exception"),
        (b"NOTICE", b"OTHER"),
        (b"one or more", b"no"),
        (b"information regarding", b"information\n# regarding"),
        (b"SPDX-", b"See SPDX-"),
    ],
)
def test_headers_validate_spdx_rejects_changes(old, new):
    content = b"\n".join(SPDX_HEADER).replace(old, new)
    assert license.headers_validate(content, "example.py")[0] is False


@pytest.mark.parametrize("missing", [0, 1, 2])
def test_headers_validate_spdx_requires_all_fields(missing):
    content = b"\n".join(line for index, line in enumerate(SPDX_HEADER) if index != missing)
    assert license.headers_validate(content, "example.py")[0] is False


@pytest.mark.parametrize("prefix", [b"#", b"REM", b"@REM"])
@pytest.mark.parametrize("scheme", [b"http:", b"https:"])
def test_headers_validate_standard(prefix, scheme):
    content = pathlib.Path(__file__).read_bytes().split(b"\n\n", 1)[0]
    content = content.replace(b"http:", scheme).replace(b"#", prefix)
    assert license.headers_validate(content, "example.py") == (True, None)


def test_headers_validate_committee_header_only_for_that_committee():
    pekko = license.COMMITTEE_LICENSE_HEADERS["pekko"]
    assert license.headers_validate(PEKKO_HEADER, "Example.scala", pekko) == (True, None)
    assert license.headers_validate(PEKKO_HEADER, "Example.scala")[0] is False


@pytest.mark.parametrize(
    "old, new",
    [
        (b"license agreements", b"agreements"),
        (b"version 2.0", b"version 3.0"),
        (b"Apache Pekko project", b"Apache Other project"),
        (b"which was derived", b"which was not derived"),
        (b"https://www.apache.org/licenses/LICENSE-2.0", b"https://example.org/LICENSE-2.0"),
    ],
)
def test_headers_validate_committee_header_rejects_changes(old, new):
    pekko = license.COMMITTEE_LICENSE_HEADERS["pekko"]
    assert license.headers_validate(PEKKO_HEADER.replace(old, new), "Example.scala", pekko)[0] is False


def test_headers_validate_standard_header_still_passes_with_committee_headers():
    pekko = license.COMMITTEE_LICENSE_HEADERS["pekko"]
    content = pathlib.Path(__file__).read_bytes().split(b"\n\n", 1)[0]
    assert license.headers_validate(content, "example.py", pekko) == (True, None)


def _cache_with_root(tmp_path: pathlib.Path) -> safe.StatePath:
    temp_dir = safe.StatePath(tmp_path)
    cache_dir = temp_dir / "cache"
    cache_dir.path.mkdir()
    root = cache_dir / "apache-test-0.2"
    root.path.mkdir()
    return cache_dir


def _extract_test_archive(tmp_path: pathlib.Path) -> safe.StatePath:
    temp_dir = safe.StatePath(tmp_path)
    cache_dir = temp_dir / "headers_cache"
    cache_dir.path.mkdir()
    with tarfile.open(TEST_ARCHIVE) as tf:
        tf.extractall(cache_dir, filter="data")
    return cache_dir


def _files_checked(results: list[object]) -> int:
    for r in results:
        if isinstance(r, license.ArtifactResult) and (r.data is not None) and ("files_checked" in r.data):
            return r.data["files_checked"]
    return 0
