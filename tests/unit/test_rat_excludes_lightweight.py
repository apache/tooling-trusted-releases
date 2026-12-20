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

import io
import pathlib
import re
import runpy
import subprocess
import sys
import tarfile
import unittest.mock as mock
import zipfile

import pytest

import atr.rat_excludes_lightweight as lightweight
import atr.util as util

_ANCHOR = "/apache-example-1.0-src.tar.gz/apache-example-1.0"
_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _excluded(rat_lines: list[str], path_in_dir: str, anchor: str = _ANCHOR, archive_path: str | None = None) -> bool:
    # Run the converted patterns through the matcher the lightweight check itself uses, on the
    # path it would build for a file in the .rat-excludes directory
    patterns = lightweight.convert(rat_lines, anchor).patterns
    path = archive_path or (_ANCHOR + "/" + path_in_dir)
    return util.create_path_matcher(patterns, pathlib.Path(path), pathlib.Path("/"))(path)


def _make_tar(path: pathlib.Path, members: dict[str, bytes], mode: str = "w:gz") -> pathlib.Path:
    with tarfile.open(path, mode) as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


def _make_zip(path: pathlib.Path, members: dict[str, bytes]) -> pathlib.Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def _run(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    status = lightweight.main(argv, stdout=out, stderr=err)
    return status, out.getvalue(), err.getvalue()


# anchor_for


def test_anchor_for_joins_archive_and_directory() -> None:
    assert lightweight.anchor_for("a.tar.gz", "apache-a-1.0") == "/a.tar.gz/apache-a-1.0"


def test_anchor_for_empty_directory_is_archive_root() -> None:
    assert lightweight.anchor_for("a.tar.gz", "") == "/a.tar.gz"


def test_anchor_for_normalises_directory() -> None:
    assert lightweight.anchor_for("a.zip", "./top\\sub//") == "/a.zip/top/sub"


def test_anchor_for_accepts_globs() -> None:
    assert lightweight.anchor_for("apache-a-*-src.tar.gz", "*") == "/apache-a-*-src.tar.gz/*"


@pytest.mark.parametrize("archive_name", ["", "dir/a.tar.gz", "dir\\a.tar.gz"])
def test_anchor_for_rejects_bad_archive_name(archive_name: str) -> None:
    with pytest.raises(lightweight.ConversionError, match="single file name"):
        lightweight.anchor_for(archive_name, "top")


def test_anchor_for_rejects_parent_directory() -> None:
    with pytest.raises(lightweight.ConversionError, match=r"\.\."):
        lightweight.anchor_for("a.tar.gz", "top/../other")


@pytest.mark.parametrize(("archive_name", "directory"), [("a[1].tar.gz", "top"), ("a.tar.gz", "top[1]")])
def test_anchor_for_rejects_bracket(archive_name: str, directory: str) -> None:
    with pytest.raises(lightweight.ConversionError, match=r"\["):
        lightweight.anchor_for(archive_name, directory)


# convert: output patterns


def test_convert_emits_path_and_subtree_forms() -> None:
    conversion = lightweight.convert(["dist"], _ANCHOR)
    assert conversion.patterns == [f"{_ANCHOR}/dist", f"{_ANCHOR}/dist/**"]
    assert conversion.findings == []


def test_convert_trailing_slash_means_subtree() -> None:
    assert lightweight.convert(["dist/"], _ANCHOR).patterns == [f"{_ANCHOR}/dist/**"]


def test_convert_repeated_trailing_slash_means_subtree() -> None:
    assert lightweight.convert(["dist//"], _ANCHOR).patterns == [f"{_ANCHOR}/dist/**"]


def test_convert_trailing_backslash_means_subtree() -> None:
    assert lightweight.convert(["dist\\"], _ANCHOR).patterns == [f"{_ANCHOR}/dist/**"]


def test_convert_existing_double_star_is_not_doubled() -> None:
    assert lightweight.convert(["docs/**"], _ANCHOR).patterns == [f"{_ANCHOR}/docs/**"]


@pytest.mark.parametrize("line", ["./dist", "dist/.", "./dist/.", "  dist  ", "\tdist"])
def test_convert_normalises_dot_slash_and_whitespace(line: str) -> None:
    assert lightweight.convert([line], _ANCHOR).patterns[0] == f"{_ANCHOR}/dist"


def test_convert_leading_slash_is_the_rat_excludes_directory() -> None:
    # Only lines starting with "/*" are comments to RAT, so "/dist" is a pattern rooted at the
    # directory holding .rat-excludes
    conversion = lightweight.convert(["/dist"], _ANCHOR)
    assert conversion.patterns == [f"{_ANCHOR}/dist", f"{_ANCHOR}/dist/**"]
    assert conversion.findings == []


def test_convert_backslash_is_a_separator() -> None:
    assert lightweight.convert(["dev\\tools"], _ANCHOR).patterns[0] == f"{_ANCHOR}/dev/tools"


def test_convert_collapses_repeated_double_star() -> None:
    assert lightweight.convert(["docs/**/**/*.md"], _ANCHOR).patterns[0] == f"{_ANCHOR}/docs/**/*.md"


def test_convert_unwraps_ant_expression() -> None:
    assert lightweight.convert(["%ant[**/*.md]"], _ANCHOR).patterns[0] == f"{_ANCHOR}/**/*.md"


def test_convert_removes_duplicates_in_order() -> None:
    patterns = lightweight.convert(["b", "a", "./b", "b/"], _ANCHOR).patterns
    assert patterns == [f"{_ANCHOR}/b", f"{_ANCHOR}/b/**", f"{_ANCHOR}/a", f"{_ANCHOR}/a/**"]


# convert: comments and blank lines


@pytest.mark.parametrize("line", ["", "   ", "# comment", "## comment", "  # indented", "// comment"])
def test_convert_ignores_blank_and_comment_lines_silently(line: str) -> None:
    conversion = lightweight.convert([line], _ANCHOR)
    assert conversion.patterns == []
    assert conversion.findings == []


@pytest.mark.parametrize("line", ["/*.txt", "/**/generated/**", "/* C comment */"])
def test_convert_flags_slash_star_lines_that_rat_reads_as_comments(line: str) -> None:
    conversion = lightweight.convert([line], _ANCHOR)
    assert conversion.patterns == []
    [finding] = conversion.findings
    assert finding.skipped
    assert "comment" in finding.message


# convert: limitations


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("!keep.py", "negated"),
        ("%regex[.*\\.json]", "%regex"),
        ("file[1].txt", "'\\['"),
        ("%ant[file[1].txt]", "'\\['"),
        ("../outside", "'\\.\\.'"),
        ("docs/../../x", "'\\.\\.'"),
        (".", "directory itself"),
        ("./.", "directory itself"),
    ],
)
def test_convert_skips_and_flags_unconvertible_lines(line: str, reason: str) -> None:
    conversion = lightweight.convert(["keep", line], _ANCHOR)
    assert conversion.patterns == [f"{_ANCHOR}/keep", f"{_ANCHOR}/keep/**"]
    [finding] = conversion.findings
    assert finding.line_no == 2
    assert finding.line == line
    assert finding.skipped
    assert conversion.skipped == [finding]
    assert re.search(reason, finding.message)


@pytest.mark.parametrize("line", ["**", "/", "./", "**/"])
def test_convert_notes_a_pattern_that_excludes_everything(line: str) -> None:
    # Ant appends "**" to a pattern ending in "/", so "/" and "./" exclude the whole tree
    conversion = lightweight.convert([line], _ANCHOR)
    assert conversion.patterns == [f"{_ANCHOR}/**"]
    [finding] = conversion.findings
    assert not finding.skipped
    assert conversion.skipped == []
    assert "every file" in finding.message


def test_convert_reports_line_numbers_counting_blank_and_comment_lines() -> None:
    conversion = lightweight.convert(["# header", "", "dist", "!x"], _ANCHOR)
    assert [finding.line_no for finding in conversion.findings] == [4]


# convert: matching semantics through the lightweight matcher


def test_bare_name_matches_only_at_the_rat_excludes_directory() -> None:
    assert _excluded(["dist"], "dist")
    assert _excluded(["dist"], "dist/sub/x.py")
    assert not _excluded(["dist"], "sub/dist/x.py")


def test_single_star_does_not_cross_directories_but_excludes_matched_directories() -> None:
    assert _excluded(["dev/*"], "dev/a.py")
    # dev/* matches the directory dev/breeze, and RAT does not descend into excluded directories
    assert _excluded(["dev/*"], "dev/breeze/x.py")
    assert not _excluded(["dev/*"], "other/dev/a.py")


def test_extension_glob_is_root_only() -> None:
    assert _excluded(["*.py"], "a.py")
    assert not _excluded(["*.py"], "sub/a.py")


def test_dotfile_glob_is_root_only() -> None:
    # ".*json" is a glob, not a regular expression: a root-level dotfile ending in json
    assert _excluded([".*json"], ".eslintrc.json")
    assert not _excluded([".*json"], "sub/.eslintrc.json")
    assert not _excluded([".*json"], "package.json")


def test_double_star_matches_at_any_depth() -> None:
    assert _excluded(["**/tests/*"], "tests/x.py")
    assert _excluded(["**/tests/*"], "a/b/tests/x.py")
    assert _excluded(["**/tests/*"], "a/b/tests/unit/x.py")
    assert not _excluded(["**/tests/*"], "a/b/test/x.py")


def test_question_mark_matches_one_character() -> None:
    assert _excluded(["a?.py"], "ab.py")
    assert not _excluded(["a?.py"], "abc.py")


def test_patterns_do_not_match_other_archives() -> None:
    assert not _excluded(["dist"], "", archive_path="/other-1.0.tar.gz/apache-example-1.0/dist/x.py")


def test_wildcard_anchor_matches_any_archive_and_top_directory() -> None:
    anchor = lightweight.anchor_for("*", "*")
    assert _excluded(["dist"], "", anchor=anchor, archive_path="/any-2.0.zip/any-2.0/dist/x.py")
    assert not _excluded(["dist"], "", anchor=anchor, archive_path="/any-2.0.zip/any-2.0/sub/dist/x.py")


def test_versioned_glob_anchor_matches_next_release() -> None:
    anchor = lightweight.anchor_for("apache-example-*-src.tar.gz", "apache-example-*")
    path = "/apache-example-1.1-src.tar.gz/apache-example-1.1/dist/x.py"
    assert _excluded(["dist"], "", anchor=anchor, archive_path=path)


def test_files_outside_the_rat_excludes_directory_are_not_matched() -> None:
    anchor = lightweight.anchor_for("a.tar.gz", "top/module")
    assert _excluded(["dist"], "", anchor=anchor, archive_path="/a.tar.gz/top/module/dist/x.py")
    assert not _excluded(["dist"], "", anchor=anchor, archive_path="/a.tar.gz/top/dist/x.py")


# read_source


def test_read_source_finds_rat_excludes_in_tar(tmp_path: pathlib.Path) -> None:
    archive = _make_tar(
        tmp_path / "apache-example-1.0-src.tar.gz",
        {"apache-example-1.0/README": b"x", "apache-example-1.0/.rat-excludes": b"dist\n"},
    )
    source = lightweight.read_source(str(archive))
    assert source.text == "dist\n"
    assert source.archive_name == "apache-example-1.0-src.tar.gz"
    assert source.directory == "apache-example-1.0"
    assert source.origin == "apache-example-1.0-src.tar.gz:apache-example-1.0/.rat-excludes"


def test_read_source_normalises_dot_slash_member_names(tmp_path: pathlib.Path) -> None:
    archive = _make_tar(tmp_path / "a.tar", {"./top/.rat-excludes": b"dist\n"}, mode="w")
    assert lightweight.read_source(str(archive)).directory == "top"


def test_read_source_rat_excludes_at_archive_root(tmp_path: pathlib.Path) -> None:
    archive = _make_tar(tmp_path / "a.tar.gz", {".rat-excludes": b"dist\n"})
    assert lightweight.read_source(str(archive)).directory == ""


def test_read_source_ignores_non_regular_tar_members(tmp_path: pathlib.Path) -> None:
    archive_path = tmp_path / "a.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        link = tarfile.TarInfo("top/sub/.rat-excludes")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
        data = b"dist\n"
        info = tarfile.TarInfo("top/.rat-excludes")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    source = lightweight.read_source(str(archive_path))
    assert source.directory == "top"
    assert source.text == "dist\n"


def test_read_source_finds_rat_excludes_in_zip(tmp_path: pathlib.Path) -> None:
    archive = _make_zip(tmp_path / "a-1.0.zip", {"a-1.0/": b"", "a-1.0/.rat-excludes": b"build/\n"})
    source = lightweight.read_source(str(archive))
    assert source.text == "build/\n"
    assert source.archive_name == "a-1.0.zip"
    assert source.directory == "a-1.0"


def test_read_source_ignores_zip_directory_named_rat_excludes(tmp_path: pathlib.Path) -> None:
    archive = _make_zip(tmp_path / "a.zip", {"top/.rat-excludes/": b"", "top/x.py": b""})
    with pytest.raises(lightweight.ConversionError, match=r"No \.rat-excludes"):
        lightweight.read_source(str(archive))


def test_read_source_plain_file_uses_wildcard_anchor(tmp_path: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_bytes(b"dist\n\xff\n")
    source = lightweight.read_source(str(path))
    assert source.archive_name == "*"
    assert source.directory == "*"
    assert source.origin == str(path)
    # Invalid UTF-8 is replaced rather than failing the run
    assert source.text == "dist\n\ufffd\n"


@pytest.mark.parametrize("maker", [_make_tar, _make_zip])
def test_read_source_without_rat_excludes(tmp_path: pathlib.Path, maker) -> None:
    archive = maker(tmp_path / ("a.tar.gz" if maker is _make_tar else "a.zip"), {"top/x.py": b"x"})
    with pytest.raises(lightweight.ConversionError, match=r"No \.rat-excludes file found"):
        lightweight.read_source(str(archive))


@pytest.mark.parametrize("maker", [_make_tar, _make_zip])
def test_read_source_with_several_rat_excludes(tmp_path: pathlib.Path, maker) -> None:
    archive = maker(
        tmp_path / ("a.tar.gz" if maker is _make_tar else "a.zip"),
        {"top/.rat-excludes": b"a\n", "top/sub/.rat-excludes": b"b\n"},
    )
    with pytest.raises(lightweight.ConversionError, match=r"Found 2 .rat-excludes files .*top/.rat-excludes"):
        lightweight.read_source(str(archive))


@pytest.mark.parametrize("maker", [_make_tar, _make_zip])
def test_read_source_rejects_oversized_member(tmp_path: pathlib.Path, maker) -> None:
    archive = maker(
        tmp_path / ("a.tar.gz" if maker is _make_tar else "a.zip"),
        {"top/.rat-excludes": b"x" * (lightweight.MAX_BYTES + 1)},
    )
    with pytest.raises(lightweight.ConversionError, match="larger than"):
        lightweight.read_source(str(archive))


def test_read_source_rejects_oversized_plain_file(tmp_path: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_bytes(b"x" * (lightweight.MAX_BYTES + 1))
    with pytest.raises(lightweight.ConversionError, match="larger than"):
        lightweight.read_source(str(path))


def test_read_source_accepts_file_at_size_limit(tmp_path: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_bytes(b"x" * lightweight.MAX_BYTES)
    assert len(lightweight.read_source(str(path)).text) == lightweight.MAX_BYTES


def test_read_source_missing_file(tmp_path: pathlib.Path) -> None:
    with pytest.raises(lightweight.ConversionError, match="Cannot read"):
        lightweight.read_source(str(tmp_path / "missing"))


def test_read_source_corrupt_tar(tmp_path: pathlib.Path) -> None:
    archive = _make_tar(tmp_path / "a.tar.gz", {"top/.rat-excludes": b"dist\n"})
    with mock.patch.object(lightweight.tarfile.TarFile, "getmembers", side_effect=tarfile.ReadError("truncated")):
        with pytest.raises(lightweight.ConversionError, match=r"Cannot read archive .*truncated"):
            lightweight.read_source(str(archive))


def test_read_source_corrupt_zip(tmp_path: pathlib.Path) -> None:
    archive = _make_zip(tmp_path / "a.zip", {"top/.rat-excludes": b"dist\n"})
    with mock.patch.object(lightweight.zipfile, "ZipFile", side_effect=zipfile.BadZipFile("bad")):
        with pytest.raises(lightweight.ConversionError, match=r"Cannot read archive .*bad"):
            lightweight.read_source(str(archive))


def test_read_source_tar_member_without_content(tmp_path: pathlib.Path) -> None:
    archive = _make_tar(tmp_path / "a.tar.gz", {"top/.rat-excludes": b"dist\n"})
    with mock.patch.object(lightweight.tarfile.TarFile, "extractfile", return_value=None):
        with pytest.raises(lightweight.ConversionError, match=r"Cannot read top/\.rat-excludes"):
            lightweight.read_source(str(archive))


# main


def test_main_converts_archive(tmp_path: pathlib.Path) -> None:
    archive = _make_tar(
        tmp_path / "apache-example-1.0-src.tar.gz",
        {"apache-example-1.0/.rat-excludes": b"# generated\ndist\n%regex[.*\\.json]\n"},
    )
    status, out, err = _run([str(archive)])
    assert status == 0
    assert out.splitlines() == [f"{_ANCHOR}/dist", f"{_ANCHOR}/dist/**"]
    assert "warning: apache-example-1.0-src.tar.gz:apache-example-1.0/.rat-excludes:3: %regex" in err
    assert "warning: 1 line was not converted" in err
    assert f"note: patterns are anchored at {_ANCHOR}/" in err
    assert "--archive-name and --directory globs" in err
    assert "built-in default excludes" in err
    assert "note: wrote 2 lightweight patterns" in err


def test_main_plural_skipped_message(tmp_path: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_text("!a\n!b\n")
    status, out, err = _run([str(path)])
    assert status == 0
    assert out == ""
    assert "warning: 2 lines were not converted" in err
    assert "note: wrote 0 lightweight patterns" in err


def test_main_plain_file_uses_wildcards_and_skips_version_note(tmp_path: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_text("dist\n")
    status, out, err = _run([str(path)])
    assert status == 0
    assert out.splitlines() == ["/*/*/dist", "/*/*/dist/**"]
    assert "--archive-name and --directory globs" not in err
    assert "warning" not in err


def test_main_note_findings_are_not_warnings(tmp_path: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_text("**\n")
    status, _out, err = _run([str(path)])
    assert status == 0
    assert f"note: {path}:1: **: This pattern excludes every file" in err
    assert "warning" not in err


def test_main_overrides_archive_name_and_directory(tmp_path: pathlib.Path) -> None:
    archive = _make_zip(tmp_path / "a-1.0.zip", {"a-1.0/.rat-excludes": b"dist\n"})
    status, out, _err = _run([str(archive), "--archive-name", "a-*.zip", "--directory", "a-*"])
    assert status == 0
    assert out.splitlines() == ["/a-*.zip/a-*/dist", "/a-*.zip/a-*/dist/**"]


def test_main_strict_fails_when_a_line_is_skipped(tmp_path: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_text("dist\n!keep\n")
    status, out, _err = _run([str(path), "--strict"])
    assert status == 2
    # The convertible patterns are still printed
    assert out.splitlines() == ["/*/*/dist", "/*/*/dist/**"]


def test_main_strict_succeeds_when_everything_converts(tmp_path: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_text("dist\n")
    assert _run([str(path), "--strict"])[0] == 0


def test_main_reports_input_error(tmp_path: pathlib.Path) -> None:
    status, out, err = _run([str(tmp_path / "missing.tar.gz")])
    assert status == 1
    assert out == ""
    assert err.startswith("error: Cannot read")


def test_main_reports_bad_directory_option(tmp_path: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_text("dist\n")
    status, _out, err = _run([str(path), "--directory", "../up"])
    assert status == 1
    assert "error: Directory must not contain '..'" in err


def test_main_defaults_to_process_streams(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_text("dist\n")
    assert lightweight.main([str(path)]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["/*/*/dist", "/*/*/dist/**"]
    assert "note: wrote 2 lightweight patterns" in captured.err


def test_module_runs_as_a_script(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _REPO_ROOT / "atr" / "rat_excludes_lightweight.py"
    path = tmp_path / ".rat-excludes"
    path.write_text("dist\n!keep\n")
    monkeypatch.setattr(sys, "argv", [str(script), str(path), "--strict"])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(script), run_name="__main__")
    assert exit_info.value.code == 2
    assert capsys.readouterr().out.splitlines() == ["/*/*/dist", "/*/*/dist/**"]


@pytest.mark.parametrize(
    "script",
    [
        # The module copied and run on its own, with only the standard library
        _REPO_ROOT / "atr" / "rat_excludes_lightweight.py",
        # The wrapper, run from outside the repository as the documentation shows
        _REPO_ROOT / "scripts" / "rat_excludes_to_lightweight.py",
    ],
)
def test_script_runs_in_a_separate_process(tmp_path: pathlib.Path, script: pathlib.Path) -> None:
    path = tmp_path / ".rat-excludes"
    path.write_text("dist\n!keep\n")
    # -I ignores PYTHONPATH and the current directory, so imports must work from the script alone
    completed = subprocess.run(
        [sys.executable, "-I", str(script), str(path), "--strict"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert completed.returncode == 2, completed.stderr
    assert completed.stdout.splitlines() == ["/*/*/dist", "/*/*/dist/**"]
    assert "warning: 1 line was not converted" in completed.stderr
