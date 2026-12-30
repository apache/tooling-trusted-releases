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

import asyncio
import pathlib
import tarfile
from typing import Final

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

ASF_HEADER: Final[str] = """# Licensed to the Apache Software Foundation (ASF) under one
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


def test_headers_check_excludes_reports_broad_patterns(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    code = "def main():\n" + ("    print('hello')\n" * 20)
    for directory in ("src", "kept"):
        (root / directory).path.mkdir()
        (root / directory / "a.py").path.write_text(code)
    (root / "setup.py").path.write_text(code)

    def concerns(ignore_lines: list[str]) -> list[list[str]]:
        results = license._headers_check_core_logic(cache_dir, TEST_ARCHIVE_BASENAME, ignore_lines, "policy")
        artifact_results = [r for r in results if isinstance(r, license.ArtifactResult)]
        return [r.data["files"] for r in artifact_results if r.status == sql.CheckResultStatus.CONCERN]

    assert concerns(["*.py"]) == [["apache-test-0.2/setup.py", "apache-test-0.2/kept/a.py", "apache-test-0.2/src/a.py"]]
    # A later rule which puts files back, and a pattern for one named file, are both respected
    assert concerns(["*.py", "!**/kept/*.py"]) == [["apache-test-0.2/setup.py", "apache-test-0.2/src/a.py"]]
    assert concerns(["setup.py"]) == []
    assert len(concerns(["*"])) == 1
    assert len(concerns(["**"])) == 1
    # Two patterns for the same files are reported once
    assert len(concerns(["*.py", "**/*.py"])) == 1
    # HTML is often generated, so this check doesn't look at it, and excluding it isn't reported
    (root / "page.html").path.write_text("<html></html>")
    assert concerns(["*.html"]) == []
    (root / "design.md").path.write_text("# Design\n\n" + ("This section says how the widget works.\n" * 60))
    assert concerns(["*.md"]) == []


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


@pytest.mark.parametrize(
    ("name", "checked"),
    [
        ("Main.java", True),
        ("service.proto", True),
        ("service.thrift", True),
        ("build.gradle", True),
        ("FindThing.cmake", True),
        ("page.ftl", True),
        ("mail.vm", True),
        ("index.html", False),
        ("site.css", False),
        ("pom.xml", False),
        ("config.yaml", False),
    ],
)
def test_headers_should_check_by_file_type(name: str, checked: bool) -> None:
    assert license.headers_should_check(f"src/{name}") is checked


def test_third_party_banner_and_copyright_on_one_line_are_one_notice(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "site.js").path.write_text(ASF_HEADER + "\n/*! Copyright 2019 Widgetworks | MIT License */\n")
    results = _third_party_check(cache_dir, "test")
    suggestions = _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)
    assert [r.data["notice"] for r in suggestions] == ["Widgetworks"]


def test_third_party_banner_beside_a_copyright_holder(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    content = ASF_HEADER + "\n// Copyright 2019 Widgetworks GmbH\n/*! widgetkit v3 | MIT License */\n"
    (root / "site.js").path.write_text(content)
    results = _third_party_check(cache_dir, "test")
    suggestions = _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)
    assert [r.data["notice"] for r in suggestions] == ["Widgetworks GmbH", "widgetkit v3 | MIT License"]


def test_third_party_banner_after_code_on_its_line(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    code = "var a=1;" * 60
    (root / "site.js").path.write_text(ASF_HEADER + f"\n{code} /*! widgetkit v3 | MIT License */\n")
    results = _third_party_check(cache_dir, "test")
    suggestions = _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)
    assert [r.data["notice"] for r in suggestions] == ["widgetkit v3 | MIT License"]


def test_third_party_banner_below_header(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "site.css").path.write_text(ASF_HEADER + "\n/*! widgetkit v3 | MIT License */\nbody {}\n")
    results = _third_party_check(cache_dir, "test")
    members = [r for r in results if isinstance(r, license.MemberResult)]
    assert [(r.path, r.status) for r in members] == [("apache-test-0.2/site.css", sql.CheckResultStatus.SUGGESTION)]


def test_third_party_banner_can_name_its_license_on_a_later_line(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    banner = "/*!\n * widgetkit v3\n * @license MIT\n */"
    (root / "site.css").path.write_text(ASF_HEADER + "\n" + banner + "\nbody {}\n")
    results = _third_party_check(cache_dir, "test")
    members = [r for r in results if isinstance(r, license.MemberResult)]
    assert [(r.status, r.data["notice"]) for r in members] == [(sql.CheckResultStatus.SUGGESTION, "@license MIT")]


def test_third_party_banner_ends_where_its_comment_does(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text("This product has a font family and a margin.\n")
    minified = "/*! widgetkit v3 | MIT License */html{font-family:sans-serif}body{margin:0}\n"
    (root / "site.css").path.write_text(ASF_HEADER + "\n" + minified)
    results = _third_party_check(cache_dir, "test")
    members = [r for r in results if isinstance(r, license.MemberResult)]
    assert [(r.status, r.data["notice"]) for r in members] == [
        (sql.CheckResultStatus.SUGGESTION, "widgetkit v3 | MIT License")
    ]


def test_third_party_banner_is_not_in_a_code_string(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "site.js").path.write_text(ASF_HEADER + "\nvar x = 'MIT License';\n")
    results = _third_party_check(cache_dir, "test")
    assert results[-1].data["notices_found"] == 0


def test_third_party_banner_is_not_mentioned_by_the_words_of_an_address(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text("See https://www.apache.org/licenses/ for the terms.\n")
    banner = "/*! widgetkit v3 | MIT License | https://example.org/widgetkit */"
    (root / "site.css").path.write_text(ASF_HEADER + "\n" + banner + "\nbody {}\n")
    results = _third_party_check(cache_dir, "test")
    members = [r for r in results if isinstance(r, license.MemberResult)]
    assert [r.status for r in members] == [sql.CheckResultStatus.SUGGESTION]


@pytest.mark.parametrize(
    ("line", "holder"),
    [
        ("//  Copyright John Maddock 2006-7, 2013-20.", "John Maddock"),
        ("//  Copyright Paul A. Bristow 2007, 2013-14.", "Paul A. Bristow"),
        (" * Copyright (c) 2009\u20132011, 2014 Acme Systems Limited", "Acme Systems Limited"),
        ("# Copyright 2019, 3M Company", "3M Company"),
        ("// Copyright Owners Mutual 2020", "Owners Mutual"),
        (" * Copyright (c) 2015-present, Widgetworks, Inc.", "Widgetworks, Inc"),
        ("  ~ Copyright 2012 Widgetworks Corp", "Widgetworks Corp"),
        ("%% Copyright 2020 Widgetworks", "Widgetworks"),
        ("@rem Copyright 2020 Widgetworks", "Widgetworks"),
        ("dnl Copyright 2020 Widgetworks", "Widgetworks"),
    ],
)
def test_third_party_copyright_holder_is_left_without_years(line, holder):
    assert license._third_party_copyright_holder(line) == holder


def test_third_party_copyright_in_one_line_xml_comment(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "a.py").path.write_text(ASF_HEADER + "\n<!-- Copyright 2019 Widgetworks Ltd -->\n")
    results = _third_party_check(cache_dir, "test")
    suggestions = _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)
    assert [r.data["notice"] for r in suggestions] == ["Widgetworks Ltd"]


def test_third_party_copyright_line_of_spaces_is_quick(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "a.py").path.write_text(ASF_HEADER + "\n# Copyright" + (" " * 7000) + "\n")
    results = _third_party_check(cache_dir, "test")
    assert results[-1].data["notices_found"] == 0


def test_third_party_holder_on_several_files_has_a_result_for_each(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    for name in ("a.py", "b.py"):
        (root / name).path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd <dev@widgetworks.test>\n")
    results = _third_party_check(cache_dir, "test")
    suggestions = _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)
    assert [r.path for r in suggestions] == ["apache-test-0.2/a.py", "apache-test-0.2/b.py"]
    assert results[-1].data == {
        "files_checked": 2,
        "notices_found": 1,
        "notices_not_mentioned": 1,
        "notices": [{"name": "Widgetworks Ltd", "files": 2, "files_not_mentioned": 2}],
        "mentions_found_by_model": [],
    }


def test_third_party_holder_mentioned_in_a_maven_module_notice(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    module = cache_dir / "apache-test-0.2" / "core"
    (module / "src/main/resources/META-INF").path.mkdir(parents=True)
    (module / "src/main/resources/META-INF/NOTICE.txt").path.write_text("Includes software from Widgetworks.\n")
    (module / "src/main/java").path.mkdir(parents=True)
    source = ASF_HEADER.replace("# ", "// ") + "\n// Copyright 2019 Widgetworks\n"
    (module / "src/main/java/A.java").path.write_text(source)
    results = _third_party_check(cache_dir, "test")
    assert _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION) == []
    assert results[-1].data["notices_found"] == 1


def test_third_party_holder_mentioned_in_license(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0 + "\nThis product bundles code from Widgetworks.\n")
    (root / "a.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    results = _third_party_check(cache_dir, "test")
    assert _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION) == []
    assert results[-1].data["notices_found"] == 1


@pytest.mark.parametrize(
    ("listed", "suggestions"),
    [
        ("src/json/FloatingDecimal.java", 0),
        ("(src/json/FloatingDecimal.java).", 0),
        ("FloatingDecimal.java", 1),
        ("other/json/FloatingDecimal.java", 1),
        ("vendor/src/json/FloatingDecimal.java", 1),
    ],
)
def test_third_party_file_listed_by_path_in_license(tmp_path, listed, suggestions):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(f"This product bundles zmij, under the MIT License, in:\n    {listed}\n")
    (root / "src" / "json").path.mkdir(parents=True)
    (root / "src" / "json" / "FloatingDecimal.java").path.write_text(
        ASF_HEADER + "\n// Copyright 2025 Victor Zverovich\n"
    )
    results = _third_party_check(cache_dir, "test")
    assert len(_third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)) == suggestions


def test_third_party_holder_mentioned_by_hyphenated_file_name(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0 + "\nSee licenses/LICENSE-widgetworks.txt\n")
    (root / "a.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    results = _third_party_check(cache_dir, "test")
    assert _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION) == []


def test_third_party_holder_mentioned_in_module_notice(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    for module in ("one", "two"):
        (root / module).path.mkdir()
        (root / module / "a.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    (root / "one" / "NOTICE").path.write_text("Includes code developed by Widgetworks Ltd.\n")
    results = _third_party_check(cache_dir, "test")
    suggestions = _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)
    assert [r.path for r in suggestions] == ["apache-test-0.2/two/a.py"]


def test_third_party_holder_not_mentioned_by_apache_license_words(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "a.py").path.write_text(ASF_HEADER + "\n# Copyright 2020 Acme Systems Limited\n")
    results = _third_party_check(cache_dir, "test")
    assert len(_third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)) == 1


@pytest.mark.parametrize(
    ("holder", "notice", "suggestions"),
    [
        ("Red Hat, Inc.", "Portions copyright Red Hat.", 0),
        ("Red Hat, Inc.", "Red tape, top hat", 1),
        ("Red Hat, Inc. and/or its affiliates", "Copyright Red Hat, Inc. and/or its affiliates", 0),
        ("International Business Machines Corporation", "International Components, doing business", 1),
        ("International Business Machines Corporation", "(c) International Business Machines Corp.", 0),
        ("the original author or authors.", "Copyright 2002-2023 the original author or authors.", 0),
        ("the original author or authors.", "Written by the authors of the original.", 1),
        ("the Widgetkit developers", "Widgetkit\nCopyright 2019 Example Org", 0),
    ],
)
def test_third_party_holder_is_mentioned_by_its_name_as_a_phrase(tmp_path, holder, notice, suggestions):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "NOTICE").path.write_text(notice + "\n")
    (root / "a.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 " + holder + "\n")
    results = _third_party_check(cache_dir, "test")
    assert len(_third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)) == suggestions


@pytest.mark.asyncio
async def test_third_party_model_is_asked_once_for_files_under_the_same_documents(tmp_path, monkeypatch):
    answer = {"mentioned": "yes", "quote": "software from the Widget Works project"}
    mentions, questions = await _third_party_ask_about_one_notice(tmp_path, monkeypatch, answer)
    assert len(questions) == 1
    assert "Notice: Widgetworks Ltd" in questions[0]
    # The terms of the Apache License are left out of the question
    assert "Grant of Copyright License" not in questions[0]
    assert mentions == [
        {
            "notice": "Widgetworks Ltd",
            "files": ["apache-test-0.2/a.py", "apache-test-0.2/b.py"],
            "model": "test-model",
            "quote": "software from the Widget Works project",
        }
    ]


@pytest.mark.asyncio
async def test_third_party_model_keeps_what_it_found_when_time_runs_out(tmp_path, monkeypatch):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "NOTICE").path.write_text("Includes software from the Widget Works project.\n")
    (root / "a.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    (root / "b.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 Gadgetworks Ltd\n")
    asked: list[str] = []

    async def ask(_instructions: str, question: str) -> dict[str, str]:
        asked.append(question)
        if len(asked) > 1:
            await asyncio.sleep(60)
        return {"mentioned": "yes", "quote": "software from the Widget Works project"}

    monkeypatch.setattr(license.llm, "ask", ask)
    monkeypatch.setattr(license, "_THIRD_PARTY_MODEL_SECONDS", 0.05)
    found = license._third_party_find(cache_dir, "test")
    mentions = await license._third_party_model_mentions(found, "test-model")
    assert [mention["notice"] for mention in mentions] == ["Widgetworks Ltd"]
    assert len(asked) == 2


def test_third_party_model_mention_removes_the_suggestions_for_its_files(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    for name in ("a.py", "b.py"):
        (root / name).path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    found = license._third_party_find(cache_dir, "test")
    mention = {"notice": "Widgetworks Ltd", "files": ["apache-test-0.2/a.py"], "model": "test-model", "quote": "q"}
    results = license._third_party_results(found, [mention])
    suggestions = _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)
    assert [r.path for r in suggestions] == ["apache-test-0.2/b.py"]
    assert results[-1].data["notices"] == [{"name": "Widgetworks Ltd", "files": 2, "files_not_mentioned": 1}]
    assert results[-1].data["mentions_found_by_model"] == [mention]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        None,
        {},
        {"mentioned": "no", "quote": ""},
        {"mentioned": "unsure", "quote": "software from the Widget Works project"},
        # A quote which isn't in LICENSE or NOTICE, such as the notice from the source file
        {"mentioned": "yes", "quote": "Copyright 2019 Widgetworks Ltd"},
        {"mentioned": "yes", "quote": ""},
        {"mentioned": "yes", "quote": "the"},
    ],
)
async def test_third_party_model_needs_a_yes_with_a_quote_from_the_documents(tmp_path, monkeypatch, answer):
    mentions, _questions = await _third_party_ask_about_one_notice(tmp_path, monkeypatch, answer)
    assert mentions == []


def test_third_party_model_questions_are_one_for_each_set_of_documents(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "NOTICE").path.write_text("Apache Test\n")
    for module in ("one", "two", "three"):
        (root / module).path.mkdir()
        (root / module / "a.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    (root / "two" / "b.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    (root / "two" / "NOTICE").path.write_text("Module two\n")
    questions = license._third_party_model_questions(license._third_party_find(cache_dir, "test"))
    assert [(name, files, documents.split()) for name, files, documents in questions] == [
        ("Widgetworks Ltd", ["apache-test-0.2/one/a.py", "apache-test-0.2/three/a.py"], ["Apache", "Test"]),
        (
            "Widgetworks Ltd",
            ["apache-test-0.2/two/a.py", "apache-test-0.2/two/b.py"],
            ["Module", "two", "Apache", "Test"],
        ),
    ]


def test_third_party_model_questions_have_a_limit(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "NOTICE").path.write_text("Apache Test\n")
    for number in range(license._THIRD_PARTY_MAX_QUESTIONS + 5):
        (root / f"file{number}.py").path.write_text(ASF_HEADER + f"\n# Copyright 2019 Widgetworks{number} Ltd\n")
    questions = license._third_party_model_questions(license._third_party_find(cache_dir, "test"))
    assert len(questions) == license._THIRD_PARTY_MAX_QUESTIONS


def test_third_party_model_questions_leave_out_notices_with_no_documents(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "a.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    assert license._third_party_model_questions(license._third_party_find(cache_dir, "test")) == []


def test_third_party_source_file_with_a_legal_name_is_checked(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "LicenseChecker.java").path.write_text(ASF_HEADER + "\n// Copyright 2019 Widgetworks Ltd\n")
    (root / "LICENSE-widget.txt").path.write_text(ASF_HEADER + "\n# Copyright 2019 Gridline Ltd\n")
    results = _third_party_check(cache_dir, "test")
    suggestions = _third_party_with_status(results, sql.CheckResultStatus.SUGGESTION)
    assert [r.path for r in suggestions] == ["apache-test-0.2/LicenseChecker.java"]


def test_third_party_unreadable_file_is_recorded(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "a.py").path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    (root / "b.py").path.write_text(ASF_HEADER)
    (root / "b.py").path.chmod(0)
    results = _third_party_check(cache_dir, "test")
    exceptions = _third_party_with_status(results, sql.CheckResultStatus.EXCEPTION)
    assert [r.path for r in exceptions] == ["apache-test-0.2/b.py"]
    assert results[-1].data["notices_found"] == 1


def test_third_party_ignores_own_license_tag(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "own.js").path.write_text(ASF_HEADER + "\n/** @license Apache-2.0 */\n")
    results = _third_party_check(cache_dir, "test")
    assert results[-1].data["notices_found"] == 0


@pytest.mark.parametrize(
    "line",
    [
        "# Copyright 2024 The Apache Software Foundation",
        "# Copyright 2024 The Apache Test Authors",
        "# Copyright 2024 Widgetkit project contributors",
        "# Copyright [yyyy] [name of copyright owner]",
        ' * COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND ANY EXPRESS OR',
        " * COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT",
        'banner = "Copyright 2019 Widgetworks Ltd"',
    ],
)
def test_third_party_ignores_own_and_placeholder_copyright(tmp_path, line):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "a.py").path.write_text(ASF_HEADER + "\n" + line + "\n")
    results = _third_party_check(cache_dir, "widgetkit")
    assert results[-1].data["notices_found"] == 0


def test_third_party_skips_files_without_apache_header(tmp_path):
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "a.py").path.write_text("# Copyright 2019 Widgetworks Ltd\n")
    (root / "licenses").path.mkdir()
    (root / "licenses" / "widget.txt").path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    results = _third_party_check(cache_dir, "test")
    assert results[-1].data["files_checked"] == 0
    assert results[-1].data["notices_found"] == 0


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


def _third_party_check(cache_dir: safe.StatePath, committee_key: str, *extra_headers: bytes) -> list[license.Result]:
    return license._third_party_results(license._third_party_find(cache_dir, committee_key, extra_headers), [])


async def _third_party_ask_about_one_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, answer: dict[str, str] | None
) -> tuple[list[dict], list[str]]:
    """The mentions found in a release with a notice on two files, given the model's answer."""
    cache_dir = _cache_with_root(tmp_path)
    root = cache_dir / "apache-test-0.2"
    (root / "LICENSE").path.write_text(constants.APACHE_LICENSE_2_0)
    (root / "NOTICE").path.write_text("Apache Test\nIncludes software from the\nWidget Works project.\n")
    for name in ("a.py", "b.py"):
        (root / name).path.write_text(ASF_HEADER + "\n# Copyright 2019 Widgetworks Ltd\n")
    questions: list[str] = []

    async def ask(_instructions: str, question: str) -> dict[str, str] | None:
        questions.append(question)
        return answer

    monkeypatch.setattr(license.llm, "ask", ask)
    found = license._third_party_find(cache_dir, "test")
    return await license._third_party_model_mentions(found, "test-model"), questions


def _third_party_with_status(
    results: list[license.Result], status: sql.CheckResultStatus
) -> list[license.MemberResult]:
    return [r for r in results[:-1] if isinstance(r, license.MemberResult) and (r.status == status)]
