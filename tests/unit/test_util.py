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
import os
import pathlib
import stat
import unittest.mock as mock

import aiohttp
import pytest

import atr.models.safe as safe
import atr.models.sql as sql
import atr.util as util


async def test_atomic_modify_file_creates_a_missing_file(tmp_path: pathlib.Path):
    file_path = tmp_path / "missing" / "example.json"

    await util.atomic_modify_file(file_path, lambda content: content + "modified")

    assert file_path.read_text(encoding="utf-8") == "modified"


async def test_check_propagation_requires_every_server(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(util, "_propagation_addresses", mock.AsyncMock(return_value=["192.0.2.1", "192.0.2.2"]))
    monkeypatch.setattr(util, "_propagation_probe", _probe_missing_from_second_server)

    summary = await util.check_propagation(
        util.SvnPublishTarget.RELEASE, "https://downloads.apache.org/example", ["a.tar.gz", "b.tar.gz"]
    )

    assert summary.reachable == 1
    assert [outcome.error for outcome in summary.missing] == ["192.0.2.2: HTTP 404"]


@pytest.mark.parametrize(
    ("checker", "name"),
    [
        ("atr.tasks.checks.license.headers", "License Headers"),
        ("atr.tasks.checks.license.third_party", "Third Party Licenses"),
        ("atr.tasks.checks.sbom.score", "SBOM Score"),
    ],
)
def test_checker_display_name(checker: str, name: str):
    assert util.checker_display_name(checker) == name


def test_chmod_directories_does_not_follow_symlinks(tmp_path: pathlib.Path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "link").symlink_to(outside, target_is_directory=True)

    util.chmod_directories(tree, 0o755)

    assert stat.S_IMODE(outside.stat().st_mode) == 0o700


def test_chmod_files_does_not_change_directory_permissions(tmp_path: pathlib.Path):
    subdir = tmp_path / "subdir"
    subdir.mkdir()
    os.chmod(subdir, 0o700)
    test_file = subdir / "test.txt"
    test_file.write_text("content")

    util.chmod_files(tmp_path, 0o444)

    dir_mode = stat.S_IMODE(subdir.stat().st_mode)
    assert dir_mode == 0o700


def test_chmod_files_handles_empty_directory(tmp_path: pathlib.Path):
    util.chmod_files(tmp_path, 0o444)


def test_chmod_files_handles_multiple_files(tmp_path: pathlib.Path):
    files = [tmp_path / f"file{i}.txt" for i in range(5)]
    for f in files:
        f.write_text("content")
        os.chmod(f, 0o644)

    util.chmod_files(tmp_path, 0o400)

    for f in files:
        file_mode = stat.S_IMODE(f.stat().st_mode)
        assert file_mode == 0o400


def test_chmod_files_handles_nested_directories(tmp_path: pathlib.Path):
    nested_dir = tmp_path / "subdir" / "nested"
    nested_dir.mkdir(parents=True)
    file1 = tmp_path / "root.txt"
    file2 = tmp_path / "subdir" / "mid.txt"
    file3 = nested_dir / "deep.txt"
    for f in [file1, file2, file3]:
        f.write_text("content")
        os.chmod(f, 0o644)

    util.chmod_files(tmp_path, 0o444)

    for f in [file1, file2, file3]:
        file_mode = stat.S_IMODE(f.stat().st_mode)
        assert file_mode == 0o444


def test_chmod_files_sets_custom_permissions(tmp_path: pathlib.Path):
    test_file = tmp_path / "test.txt"
    test_file.write_text("content")
    os.chmod(test_file, 0o644)

    util.chmod_files(tmp_path, 0o400)

    file_mode = stat.S_IMODE(test_file.stat().st_mode)
    assert file_mode == 0o400


def test_chmod_files_sets_default_permissions(tmp_path: pathlib.Path):
    test_file = tmp_path / "test.txt"
    test_file.write_text("content")
    os.chmod(test_file, 0o644)

    util.chmod_files(tmp_path, 0o444)

    file_mode = stat.S_IMODE(test_file.stat().st_mode)
    assert file_mode == 0o444


@pytest.mark.parametrize(
    ("lines", "matches"),
    [
        (["**"], True),
        (["/**"], True),
        (["**/"], True),
        (["**", "!**"], False),
        (["!"], False),
        (["\\"], False),
        (["!", "*.py"], True),
    ],
)
def test_create_path_matcher_accepts_patterns_gitignore_parser_raises_on(lines: list[str], matches: bool):
    matcher = util.create_path_matcher(lines, None, pathlib.Path("/"))
    assert matcher("/src/a.py") is matches


async def test_create_hard_link_clone_reuses_existing_destination_directory(tmp_path: pathlib.Path):
    first_source = tmp_path / "first"
    first_source.mkdir()
    (first_source / "apache-39.pom").write_text("first")
    second_source = tmp_path / "second"
    second_source.mkdir()
    (second_source / "maven-parent-49.pom").write_text("second")

    dest = safe.StatePath(tmp_path) / "downloads" / "maven" / "pom"
    await util.create_hard_link_clone(safe.StatePath(first_source), dest, exist_ok=False)
    await util.create_hard_link_clone(safe.StatePath(second_source), dest, exist_ok=False)

    dest_path = pathlib.Path(dest)
    assert (dest_path / "apache-39.pom").read_text() == "first"
    assert (dest_path / "maven-parent-49.pom").read_text() == "second"
    assert (dest_path / "apache-39.pom").stat().st_ino == (first_source / "apache-39.pom").stat().st_ino


def test_download_page_problems_accepts_mirrored_links():
    page = """
    <a href="https://www.apache.org/dyn/closer.lua/example/1.0/example-1.0-src.tar.gz?action=download">src</a>
    <a href="https://downloads.apache.org/example/1.0/example-1.0-src.tar.gz.asc">asc</a>
    <a href="https://downloads.apache.org/example/1.0/example-1.0-src.tar.gz.sha512">sha512</a>
    <a href="https://dlcdn.apache.org/example/1.0/example-1.0-bin.zip">bin</a>
    <a href="https://downloads.apache.org/example/1.0/example-1.0-bin.zip.asc">asc</a>
    <a href="https://downloads.apache.org/example/1.0/example-1.0-bin.zip.sha512">sha512</a>
    <a href="//downloads.apache.org/example/sub/KEYS">KEYS</a>
    """
    artifacts = [_artifact("example-1.0-src.tar.gz", "source"), _artifact("example-1.0-bin.zip", "binary")]
    assert util.download_page_problems("https://example.apache.org/download.cgi", page, "example", artifacts) == []


def test_download_page_problems_reports_misplaced_links():
    page = """
    <a href="https://downloads.apache.org/example/1.0/example-1.0-src.tar.gz">src</a>
    <a href="https://downloads.apache.org/example/1.0/example-1.0-src.tar.gz.sha512">sha512</a>
    <a href="https://www.apache.org/dyn/closer.lua/example/0.9/example-0.9-src.tar.gz">old src</a>
    <a href="https://dist.apache.org/repos/dist/release/example/KEYS">KEYS</a>
    """
    artifacts = [_artifact("example-1.0-src.tar.gz", "source")]
    assert util.download_page_problems("https://example.apache.org/download.html", page, "example", artifacts) == [
        "The page does not link to a source artifact of this release through closer.lua.",
        "example-1.0-src.tar.gz is linked on downloads.apache.org, not through closer.lua.",
        "example-1.0-src.tar.gz has no link to https://downloads.apache.org/example/1.0/example-1.0-src.tar.gz.asc.",
        "The page links to dist.apache.org, which download pages must not do.",
        "The page has no link to a KEYS file under https://downloads.apache.org/example/.",
    ]


def test_download_page_url_error_accepts_https():
    assert util.download_page_url_error("https://example.apache.org/download") is None


def test_download_page_url_error_rejects_http():
    assert util.download_page_url_error("http://example.apache.org/download") == "Must use https"


def test_download_page_url_error_rejects_literal_ip():
    assert util.download_page_url_error("https://192.0.2.1/download") == "Must not use a literal IP address"
    assert util.download_page_url_error("https://[2001:db8::1]/download") == "Must not use a literal IP address"


def test_email_from_uid_avoids_redos():
    assert util.email_from_uid(("<" * 4096) + "alice@example.org>") == "alice@example.org"


@pytest.mark.parametrize(
    ("uid", "expected"),
    [
        ("Alice Example <Alice@Example.org>", "alice@example.org"),
        ("alice@apache.org", "alice@apache.org"),
        ("Alice <alice\n\nmQENBA==@example.org>", None),
        ("0\n\nmQENBA==\n=AAAA\nz@apache.org", None),
        ("alice@apache.org\n", None),
        ("Alice <alice example.org>", None),
        (f"Alice <{'a' * 65}@example.org>", None),
    ],
)
def test_email_from_uid_returns_only_a_plain_address(uid: str, expected: str | None):
    assert util.email_from_uid(uid) == expected


def test_json_for_script_element_escapes_correctly():
    payload = ["example.txt", "</script><script>alert(1)</script>", "apple&banana"]

    serialized = util.json_for_script_element(payload)

    assert "</script>" not in serialized
    assert "<script>" not in serialized
    assert "apple&banana" not in serialized
    assert "apple\\u0026banana" in serialized
    assert json.loads(serialized) == payload


def test_normalized_url_distinguishes_different_pages():
    assert util.normalized_url("https://example.org/a") != util.normalized_url("https://example.org/b")


def test_normalized_url_equates_cosmetic_differences():
    normalized = util.normalized_url("https://Example.org:443/download/")
    assert normalized == util.normalized_url("https://example.org/download")


async def test_number_of_release_files_counts_paths_with_spaces(monkeypatch, tmp_path: pathlib.Path):
    (tmp_path / "filename with spaces.txt").write_text("content")
    nested = tmp_path / "nested directory"
    nested.mkdir()
    (nested / "nested file with spaces.txt").write_text("content")

    monkeypatch.setattr(util.paths, "release_directory_revision", lambda release: tmp_path)

    assert await util.number_of_release_files(object()) == 2


async def test_pinned_resolver_pins_only_its_host():
    resolver = util.PinnedResolver("downloads.apache.org", "192.0.2.1")
    inner = mock.AsyncMock()
    inner.resolve.return_value = [{"host": "192.0.2.9", "port": 443}]
    resolver._PinnedResolver__resolver = inner

    pinned = await resolver.resolve("downloads.apache.org", 443)

    assert [(result["hostname"], result["host"]) for result in pinned] == [("downloads.apache.org", "192.0.2.1")]
    assert await resolver.resolve("archive.apache.org", 443) == inner.resolve.return_value


async def test_public_resolver_allows_global_addresses():
    resolver = util.PublicResolver()
    inner = mock.AsyncMock()
    inner.resolve.return_value = [{"host": "93.184.216.34", "port": 443}]
    resolver._PublicResolver__resolver = inner

    assert await resolver.resolve("example.apache.org", 443) == inner.resolve.return_value


async def test_public_resolver_rejects_non_global_addresses():
    resolver = util.PublicResolver()
    inner = mock.AsyncMock()
    inner.resolve.return_value = [{"host": "10.0.0.1", "port": 443}]
    resolver._PublicResolver__resolver = inner

    with pytest.raises(aiohttp.ClientConnectionError):
        await resolver.resolve("internal.apache.org", 443)


async def test_read_file_for_viewer_hides_exception_details(tmp_path: pathlib.Path):
    path = tmp_path / "private.txt"
    path.write_text("content")
    error = PermissionError(13, "Permission denied", str(path))

    with mock.patch.object(util.aiofiles, "open", side_effect=error):
        content, _, _, error_message = await util.read_file_for_viewer(safe.StatePath(path), 1024)

    assert content is None
    assert error_message == "An error occurred reading the file"


def test_version_key_error_rejects_too_long():
    assert util.version_key_error("1" * safe.MAX_VERSION_LENGTH) is None
    assert util.version_key_error("1" * (safe.MAX_VERSION_LENGTH + 1)) is not None


def _artifact(name: str, classification: str) -> sql.Artifact:
    return sql.Artifact(
        project_key="example",
        version="1.0",
        artifact_path=name,
        signature_path=f"{name}.asc",
        checksum_path=f"{name}.sha512",
        classification=classification,
        download_path_suffix="example/1.0",
    )


async def _probe_missing_from_second_server(
    http_session: aiohttp.ClientSession, rel_path: str, public_url: str, server: str
) -> util.PropagationOutcome:
    ok = (server, rel_path) != ("192.0.2.2", "b.tar.gz")
    return util.PropagationOutcome(
        rel_path=rel_path,
        public_url=public_url,
        ok=ok,
        status=200 if ok else 404,
        error=None if ok else f"{server}: HTTP 404",
    )
