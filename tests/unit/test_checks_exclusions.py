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
from typing import Final

import pytest

import atr.models.safe as safe
import atr.models.sql as sql
import atr.tasks.checks.exclusions as exclusions
import atr.tasks.checks.license as license

_POM: Final[str] = (
    "<project><build><plugins>"
    "<plugin><artifactId>maven-jar-plugin</artifactId><excludes><exclude>**/*.c</exclude></excludes></plugin>"
    "<plugin><artifactId>apache-rat-plugin</artifactId><configuration><excludes>"
    "<!-- <exclude>**/*.java</exclude> -->"
    "<exclude>**/*.py</exclude><inputExclude>target/**</inputExclude>"
    "</excludes></configuration></plugin>"
    "</plugins></build></project>"
)
_CODE: Final[str] = "def main():\n" + ("    print('hello')\n" * 20)
_DOCUMENT: Final[str] = "# Design\n\n" + ("This section says how the widget works.\n" * 60)
_HEADER: Final[str] = "# " + license.HTTP_APACHE_LICENSE_HEADER.decode() + "\n" + _CODE
_POLICY: Final[str] = "the RAT excludes in the release policy"


def test_broad_exclusions_apply_below_their_directory() -> None:
    files = ["root/module/src/a.py", "root/other/b.py", "root/module/README.md"]
    found = exclusions.broad_exclusions(
        "root/module/pom.xml", exclusions.OWN_CHECK, "root/module", ["**/*.py", "target/**"], files
    )
    assert [(each.pattern, each.covered) for each in found] == [("**/*.py", ["root/module/src/a.py"])]


@pytest.mark.parametrize(
    ("pattern", "covered"),
    [
        ("webui/**/*.js", ["webui/app.js", "webui/src/deep/view.js"]),
        ("**/src/**/*.js", ["server/src/main.js", "webui/src/deep/view.js"]),
        ("**/src/deep/**/*.js", ["webui/src/deep/view.js"]),
        ("src/**/*.js", []),
        ("**/**/*.js", ["server/src/main.js", "top.js", "webui/app.js", "webui/src/deep/view.js"]),
    ],
)
def test_broad_exclusions_can_be_for_one_directory_tree(pattern: str, covered: list[str]) -> None:
    files = ["server/src/main.js", "top.js", "webui/app.js", "webui/src/deep/view.js", "webui/src/deep/view.py"]
    found = exclusions.broad_exclusions(_POLICY, exclusions.RAT_CHECK, "", [pattern], files)
    assert [each.covered for each in found] == [covered]


@pytest.mark.parametrize(
    ("pattern", "covered"),
    [
        ("/**/*.py", ["root/b.py", "root/src/a.py"]),
        ("./**/*.py", ["root/b.py", "root/src/a.py"]),
        ("*.py", ["root/b.py", "root/src/a.py"]),
        ("/*.py", ["root/b.py"]),
        ("/*", ["root/b.py", "root/notes.txt"]),
        ("*", ["root/b.py", "root/notes.txt", "root/src/a.py"]),
    ],
)
def test_broad_exclusions_anchored_to_their_directory(pattern: str, covered: list[str]) -> None:
    files = ["root/b.py", "root/notes.txt", "root/src/a.py"]
    found = exclusions.broad_exclusions("root/.rat-excludes", exclusions.RAT_CHECK, "root", [pattern], files)
    assert [each.covered for each in found] == [covered]


def test_broad_exclusions_are_limited_in_number() -> None:
    patterns = [f"module{number}/**/*.js" for number in range(exclusions._BROAD_PATTERNS_MAX + 50)]
    found = exclusions.broad_exclusions(_POLICY, exclusions.RAT_CHECK, "", patterns, ["module7/app.js"])
    assert len(found) == exclusions._BROAD_PATTERNS_MAX


def test_broad_exclusions_covering_the_same_files_are_listed_once() -> None:
    found = exclusions.broad_exclusions(_POLICY, exclusions.RAT_CHECK, "", ["**/*.js", "**/*.JS"], ["webui/app.js"])
    assert [each.pattern for each in found] == ["**/*.js"]


@pytest.mark.parametrize(
    ("mode", "status"),
    [
        (sql.LicenseCheckMode.RAT, sql.CheckResultStatus.SUGGESTION),
        (sql.LicenseCheckMode.LIGHTWEIGHT, sql.CheckResultStatus.CONCERN),
        (sql.LicenseCheckMode.PRE_CHECKED, sql.CheckResultStatus.CONCERN),
    ],
)
def test_check_in_rat_mode_records_a_suggestion_at_most(
    tmp_path: pathlib.Path, mode: sql.LicenseCheckMode, status: sql.CheckResultStatus
) -> None:
    archive_dir = _archive(tmp_path, {"module/pom.xml": _POM, "module/src/a.py": _CODE})
    found = exclusions._check_core_logic(archive_dir, mode)
    assert _statuses(found) == [status]
    assert found[0].message == (
        "**/*.py in apache-test-0.2/module/pom.xml is a broad exclusion,"
        " which leaves 1 source file out of your own license check"
    )
    is_concern = status == sql.CheckResultStatus.CONCERN
    assert found[-1].data == {"broad_exclusions": 1, "concerns": int(is_concern), "suggestions": int(not is_concern)}


def test_check_reads_licenserc_paths_ignore(tmp_path: pathlib.Path) -> None:
    licenserc = "header:\n  license:\n    spdx-id: Apache-2.0\n  paths-ignore:\n    - '**/*.py'\n    - 'dist'\n"
    archive_dir = _archive(tmp_path, {".licenserc.yaml": licenserc, "src/a.py": _CODE})
    found = exclusions._check_core_logic(archive_dir, sql.LicenseCheckMode.PRE_CHECKED)
    assert _statuses(found) == [sql.CheckResultStatus.CONCERN]
    assert found[0].data["set_in"] == "apache-test-0.2/.licenserc.yaml"


@pytest.mark.parametrize(
    ("mode", "concerns"),
    [(sql.LicenseCheckMode.RAT, 0), (sql.LicenseCheckMode.LIGHTWEIGHT, 1), (sql.LicenseCheckMode.PRE_CHECKED, 1)],
)
def test_check_reads_rat_excludes_unless_the_rat_check_does(
    tmp_path: pathlib.Path, mode: sql.LicenseCheckMode, concerns: int
) -> None:
    archive_dir = _archive(tmp_path, {".rat-excludes": "# ours\n**/*.py\n", "src/a.py": _CODE})
    found = exclusions._check_core_logic(archive_dir, mode)
    assert len(_statuses(found)) == concerns


def test_check_reads_rat_plugin_excludes_in_pom(tmp_path: pathlib.Path) -> None:
    archive_dir = _archive(tmp_path, {"module/pom.xml": _POM, "module/src/a.py": _CODE, "other/b.py": _CODE})
    found = exclusions._check_core_logic(archive_dir, sql.LicenseCheckMode.PRE_CHECKED)
    assert _statuses(found) == [sql.CheckResultStatus.CONCERN]
    assert found[0].data["files"] == ["apache-test-0.2/module/src/a.py"]
    assert found[-1].data == {"broad_exclusions": 1, "concerns": 1, "suggestions": 0}


def test_documents_are_a_suggestion(tmp_path: pathlib.Path) -> None:
    archive_dir = _archive(tmp_path, {"docs/design.md": _DOCUMENT, "data/values.json": "{}"})
    exclusion = exclusions.Exclusion(_POLICY, exclusions.RAT_CHECK, "**", exclusions.files_in(archive_dir))
    found = exclusions.finding(archive_dir, exclusion)
    assert found is not None
    assert found.status == sql.CheckResultStatus.SUGGESTION
    assert found.data["files"] == ["apache-test-0.2/docs/design.md"]


def test_files_with_a_license_header_are_reported_too(tmp_path: pathlib.Path) -> None:
    archive_dir = _archive(tmp_path, {"src/a.py": _HEADER})
    exclusion = exclusions.Exclusion(_POLICY, exclusions.RAT_CHECK, "**/*.py", exclusions.files_in(archive_dir))
    found = exclusions.finding(archive_dir, exclusion)
    assert found is not None
    assert found.message == (
        "**/*.py in the RAT excludes in the release policy is a broad exclusion,"
        " which leaves 1 source file out of ATR's Apache RAT check"
    )


def test_generated_files_are_not_source_code(tmp_path: pathlib.Path) -> None:
    archive_dir = _archive(tmp_path, {"web/app.min.js": _CODE})
    exclusion = exclusions.Exclusion(_POLICY, exclusions.RAT_CHECK, "**/*.js", exclusions.files_in(archive_dir))
    assert exclusions.finding(archive_dir, exclusion) is None


@pytest.mark.parametrize(
    ("pattern", "broad"),
    [
        ("**", True),
        ("*", True),
        ("**/*.md", True),
        ("*.md", True),
        ("**/*.py", True),
        ("/**/*.py", True),
        ("**/*.JAVA", True),
        ("**/*.less", True),
        ("**/*.vue", True),
        ("/*", True),
        ("**/*.*", True),
        ("**/**", True),
        ("**/docs/*.md", True),
        ("docs/*", False),
        ("docs/**/*", False),
        ("webui/**/*.js", True),
        ("**/.skills/**/*.py", True),
        ("*.py", True),
        ("/*.py", True),
        ("docs/*.py", False),
        ("web*/**/*.js", False),
        # Broad whatever the type of file, though nothing is reported for files no check reads
        ("**/*.json", True),
        ("*.html", True),
        ("docs/guide.md", False),
        # Some of the files of a type, which is a choice about those files
        ("Test*.java", False),
        ("**/IT*.java", False),
        ("src/**/*.min.js", False),
        ("a/b/c/d/e/f/g/h/i/**/*.js", True),
        ("a/b/c/d/e/f/g/h/i/j/**/*.js", False),
    ],
)
def test_is_broad(pattern: str, broad: bool) -> None:
    assert exclusions.is_broad(pattern) is broad


@pytest.mark.parametrize(
    ("licenserc", "patterns"),
    [
        ("header:\n  paths-ignore:\n    - '**/*.py'\n    - dist\n", ["**/*.py", "dist"]),
        ("header:\n  - paths-ignore: ['**/*.py']\n  - paths-ignore: ['**/*.md']\n", ["**/*.py", "**/*.md"]),
        ("released: 2019-02-30\nheader:\n  paths-ignore:\n    - x: y\n    - docs\n", ["docs"]),
        ("a: &a [x, x]\nheader:\n  paths-ignore:\n    - *a\n", []),
        ("header: [unclosed\n", []),
        ("header:\n  paths-ignore:\n    - '**/*.py'\n  # \x07\n", []),
        ("- not\n- a mapping\n", []),
        ("[a, b]: c\n", []),
        ("header:\n  paths-ignore:\n" + ("    - '**/*.py'\n" * 2000), []),
    ],
)
def test_licenserc_patterns(licenserc: str, patterns: list[str]) -> None:
    assert exclusions._licenserc_patterns(licenserc) == patterns


def test_pom_patterns_come_from_the_rat_plugin_only() -> None:
    assert exclusions._pom_patterns(_POM) == ["**/*.py", "target/**"]


def test_scripts_with_no_extension_are_source_files(tmp_path: pathlib.Path) -> None:
    archive_dir = _archive(tmp_path, {"bin/run": "#!/bin/sh\necho hello\n", "bin/data": "1 2 3\n"})
    exclusion = exclusions.Exclusion(_POLICY, exclusions.RAT_CHECK, "*", exclusions.files_in(archive_dir))
    found = exclusions.finding(archive_dir, exclusion)
    assert found is not None
    assert found.data["files"] == ["apache-test-0.2/bin/run"]


def test_source_files_are_a_concern(tmp_path: pathlib.Path) -> None:
    archive_dir = _archive(tmp_path, {"src/a.py": _CODE, "docs/design.md": _DOCUMENT})
    exclusion = exclusions.Exclusion(_POLICY, exclusions.RAT_CHECK, "**", exclusions.files_in(archive_dir))
    found = exclusions.finding(archive_dir, exclusion)
    assert found is not None
    assert found.status == sql.CheckResultStatus.CONCERN
    assert found.data["files"] == ["apache-test-0.2/src/a.py"]


def _archive(tmp_path: pathlib.Path, files: dict[str, str]) -> safe.StatePath:
    archive_dir = safe.StatePath(tmp_path) / "archive"
    for rel_path, content in files.items():
        path = archive_dir.path / "apache-test-0.2" / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return archive_dir


def _statuses(found: list[exclusions.Finding]) -> list[sql.CheckResultStatus]:
    return [each.status for each in found[:-1]]
