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
import json
import re
import unittest.mock as mock

import strictyaml

import atr.catalog_site as catalog_site
import atr.models.api as api
import atr.models.safe as safe
import atr.models.sql as sql
import atr.registry as registry


def _artifact(
    path: str,
    url: str | None,
    *,
    classification: str | None = None,
    signature_path: str | None = None,
    signature_url: str | None = None,
    checksum_path: str | None = None,
    checksum_url: str | None = None,
    sbom_path: str | None = None,
    sbom_url: str | None = None,
) -> api.CatalogArtifact:
    return api.CatalogArtifact(
        artifact_path=path,
        classification=classification,
        signature_path=signature_path,
        checksum_path=checksum_path,
        sbom_path=sbom_path,
        key_fingerprint=None,
        svn_revision=None,
        managed=False,
        dated=None,
        downloadable=url is not None,
        artifact_url=url,
        signature_url=signature_url,
        checksum_url=checksum_url,
        sbom_url=sbom_url,
    )


def _redirects(htaccess: str) -> dict[str, tuple[str, int]]:
    """Where each single-qualifier query goes: {"file_name=<encoded value>": (URL, status)}.

    A condition listing several values is read back as one entry per value, with the value put
    where the rule has `%2`, which is what Apache does with it.
    """
    found: dict[str, tuple[str, int]] = {}
    conditions: list[str] = []
    for line in htaccess.splitlines()[1:]:
        if line.startswith("RewriteCond"):
            conditions.append(line)
            continue
        rule = re.fullmatch(r'RewriteRule "\^\$" "(.*)" \[R=(\d+),NE,L\]', line)
        if rule is None:
            raise ValueError(line)
        pending, conditions = conditions, []
        if len(pending) != 1:
            continue
        condition = re.fullmatch(r'RewriteCond %\{QUERY_STRING\} "\(\^\|&\)(\w+)=(.*)\(&\|\$\)"', pending[0])
        if condition is None:
            raise ValueError(pending[0])
        qualifier, pattern = condition.groups()
        target, status = rule.group(1), int(rule.group(2))
        listed = re.fullmatch(r"\((.*)\)", pattern)
        for escaped in re.split(r"(?<!\\)\|", listed.group(1)) if listed else [pattern]:
            value = re.sub(r"\\(.)", r"\1", escaped)
            # A backreference is a bare %2; a literal percent sign is written \%
            url = re.sub(r"(?<!\\)%2", lambda _: value, target) if listed else target
            key = f"{qualifier}={value}"
            if key not in found:
                found[key] = (re.sub(r"\\([%$])", r"\1", url), status)
    return found


def _version(artifacts: list[api.CatalogArtifact], version: str = "1.0.0") -> api.CatalogVersion:
    return api.CatalogVersion(
        version=safe.VersionKey(version),
        purl=f"pkg:software-id/apache.org/example@{version}",
        status="released",
        released=None,
        svn_revision=None,
        managed=False,
        cycle=None,
        artifacts=artifacts,
    )


async def test_release_page_shows_date_and_svn_revision(tmp_path) -> None:
    version = _version([])
    version.released = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    version.svn_revision = 123
    await catalog_site._write_release(
        safe.StatePath(tmp_path),
        committee=sql.Committee(key="x", name="X"),
        project=sql.Project(key="x", name="X"),
        version=version,
        root="../../",
        cle_document=None,
    )
    html = (tmp_path / "1.0.0/index.html").read_text()
    assert "01 Jan 2026" in html
    # Pages are written without the templates' indentation or blank lines
    assert all(line and (line == line.strip()) for line in html.splitlines())
    assert "svn r123" in html


def test_htaccess_maps_each_downloadable_artifact_by_its_file_name_qualifier() -> None:
    version = _version(
        [
            _artifact("apache-x-1.0.0-src.tgz", "https://mirror.example/x/apache-x-1.0.0-src.tgz?action=download"),
            _artifact("apache-x-1.0.0-bin.zip", "https://mirror.example/x/apache-x-1.0.0-bin.zip?action=download"),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert htaccess.startswith("RewriteEngine On\n")
    redirects = _redirects(htaccess)
    assert redirects["file_name=apache-x-1.0.0-src.tgz"] == (
        "https://mirror.example/x/apache-x-1.0.0-src.tgz?action=download",
        302,
    )
    assert redirects["file_name=apache-x-1.0.0-bin.zip"] == (
        "https://mirror.example/x/apache-x-1.0.0-bin.zip?action=download",
        302,
    )


def test_htaccess_addresses_the_artifact_by_the_tail_after_the_version() -> None:
    # When the file name carries the release version, subpath is the tail after it - so
    # apache-activemq-5.19.10-bin.tar.gz at 5.19.10 becomes bin.tar.gz.
    version = _version(
        [
            _artifact(
                "apache-activemq-5.19.10-bin.tar.gz",
                "https://mirror.example/activemq/apache-activemq-5.19.10-bin.tar.gz?action=download",
            )
        ],
        version="5.19.10",
    )

    htaccess = catalog_site._release_htaccess(version, "activemq", "activemq")

    assert htaccess is not None
    assert 'RewriteCond %{QUERY_STRING} "(^|&)subpath=bin\\.tar\\.gz(&|$)"' in htaccess


def test_htaccess_subpath_strips_name_tokens_when_the_version_is_absent() -> None:
    # A component bundle names files at the component's own version, so the release version
    # (2020-12) isn't in the file name. subpath then strips apache and the PMC/project names,
    # keeping the component name and its own version.
    version = _version(
        [
            _artifact(
                "apache-airflow-providers-amazon-1.0.0-bin.tar.gz",
                "https://mirror.example/airflow/apache-airflow-providers-amazon-1.0.0-bin.tar.gz?action=download",
            )
        ],
        version="2020-12",
    )

    htaccess = catalog_site._release_htaccess(version, "airflow", "airflow-providers")

    assert htaccess is not None
    assert 'RewriteCond %{QUERY_STRING} "(^|&)subpath=amazon\\-1\\.0\\.0\\-bin\\.tar\\.gz(&|$)"' in htaccess


def test_htaccess_omits_subpath_when_two_artifacts_share_the_tail() -> None:
    # Both files strip to the same tail (bin.tar.gz), so subpath can't name one - it's dropped
    # and file_name still addresses each.
    version = _version(
        [
            _artifact(
                "apache-x-1.0.0-bin.tar.gz", "https://mirror.example/x/apache-x-1.0.0-bin.tar.gz?action=download"
            ),
            _artifact("x-1.0.0-bin.tar.gz", "https://mirror.example/x/x-1.0.0-bin.tar.gz?action=download"),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert "subpath=" not in htaccess
    assert sorted(_redirects(htaccess)) == ["file_name=apache-x-1.0.0-bin.tar.gz", "file_name=x-1.0.0-bin.tar.gz"]


def test_htaccess_addresses_artifacts_by_their_class() -> None:
    # The stored classification maps to a short class token: source -> src, binary -> bin.
    version = _version(
        [
            _artifact(
                "apache-x-1.0.0-src.tgz",
                "https://mirror.example/x/apache-x-1.0.0-src.tgz?action=download",
                classification="source",
            ),
            _artifact(
                "apache-x-1.0.0-bin.zip",
                "https://mirror.example/x/apache-x-1.0.0-bin.zip?action=download",
                classification="binary",
            ),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert 'RewriteCond %{QUERY_STRING} "(^|&)class=src(&|$)"' in htaccess
    assert 'RewriteCond %{QUERY_STRING} "(^|&)class=bin(&|$)"' in htaccess


def test_htaccess_omits_classifiers_when_two_artifacts_share_all_of_them() -> None:
    # Two source tarballs identical in every classifier (class and ext both match, no os/arch):
    # no classifier combo can name one, so none is emitted - subpath and file_name still do.
    version = _version(
        [
            _artifact(
                "apache-x-1.0.0-src.tar.gz",
                "https://mirror.example/x/apache-x-1.0.0-src.tar.gz?action=download",
                classification="source",
            ),
            _artifact(
                "apache-x-1.0.0-source.tar.gz",
                "https://mirror.example/x/apache-x-1.0.0-source.tar.gz?action=download",
                classification="source",
            ),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert "class=" not in htaccess
    assert "ext=" not in htaccess
    assert "subpath=" in htaccess


def test_htaccess_combo_uses_os_alone_when_it_distinguishes() -> None:
    # Two binaries differing only by OS: os alone is the minimal unique combo, so neither
    # class (shared) nor arch (shared) appears in the rules.
    version = _version(
        [
            _artifact(
                "apache-x-1.0.0_macos_x86-64.tar.gz",
                "https://m.example/x/macos.tar.gz?action=download",
                classification="binary",
            ),
            _artifact(
                "apache-x-1.0.0_linux_x86-64.tar.gz",
                "https://m.example/x/linux.tar.gz?action=download",
                classification="binary",
            ),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert 'RewriteCond %{QUERY_STRING} "(^|&)os=macos(&|$)"' in htaccess
    assert 'RewriteCond %{QUERY_STRING} "(^|&)os=linux(&|$)"' in htaccess
    assert "class=" not in htaccess
    assert "arch=" not in htaccess


def test_htaccess_combo_needs_os_and_arch_when_neither_alone_distinguishes() -> None:
    # macos/x86-64 shares its OS with the aarch64 build and its arch with the linux build, so
    # its minimal combo is os AND arch together, emitted as two conds on one rule.
    version = _version(
        [
            _artifact(
                "apache-x-1.0.0_macos_x86-64.tar.gz",
                "https://m.example/x/mac-intel.tar.gz?action=download",
                classification="binary",
            ),
            _artifact(
                "apache-x-1.0.0_macos_aarch64.tar.gz",
                "https://m.example/x/mac-arm.tar.gz?action=download",
                classification="binary",
            ),
            _artifact(
                "apache-x-1.0.0_linux_x86-64.tar.gz",
                "https://m.example/x/linux.tar.gz?action=download",
                classification="binary",
            ),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert (
        'RewriteCond %{QUERY_STRING} "(^|&)arch=x86\\-64(&|$)"\n'
        'RewriteCond %{QUERY_STRING} "(^|&)os=macos(&|$)"\n'
        'RewriteRule "^$" "https://m.example/x/mac-intel.tar.gz?action=download" [R=302,NE,L]'
    ) in htaccess


def test_htaccess_ext_distinguishes_format_twins() -> None:
    # Same platform shipped as .tar.gz and .zip: class/os/arch are identical, so ext is the only
    # classifier that separates them, and is the whole minimal combo here.
    version = _version(
        [
            _artifact(
                "apache-x-1.0.0-linux-amd64.tar.gz",
                "https://m.example/x/l.tar.gz?action=download",
                classification="binary",
            ),
            _artifact(
                "apache-x-1.0.0-linux-amd64.zip", "https://m.example/x/l.zip?action=download", classification="binary"
            ),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert 'RewriteCond %{QUERY_STRING} "(^|&)ext=tar\\.gz(&|$)"' in htaccess
    assert 'RewriteCond %{QUERY_STRING} "(^|&)ext=zip(&|$)"' in htaccess
    assert "os=" not in htaccess
    assert "arch=" not in htaccess


def test_htaccess_addresses_signature_checksum_and_sbom_by_file_name() -> None:
    version = _version(
        [
            _artifact(
                "apache-x-1.0.0-src.tgz",
                "https://mirror.example/x/apache-x-1.0.0-src.tgz?action=download",
                signature_path="apache-x-1.0.0-src.tgz.asc",
                signature_url="https://downloads.apache.org/x/apache-x-1.0.0-src.tgz.asc",
                checksum_path="apache-x-1.0.0-src.tgz.sha512",
                checksum_url="https://downloads.apache.org/x/apache-x-1.0.0-src.tgz.sha512",
                sbom_path="apache-x-1.0.0-src.tgz.cdx.json",
                sbom_url="https://downloads.apache.org/x/apache-x-1.0.0-src.tgz.cdx.json",
            )
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    redirects = _redirects(htaccess)
    for companion in ("asc", "sha512", "cdx.json"):
        assert redirects[f"file_name=apache-x-1.0.0-src.tgz.{companion}"] == (
            f"https://downloads.apache.org/x/apache-x-1.0.0-src.tgz.{companion}",
            302,
        )
    assert redirects["file_name=apache-x-1.0.0-src.tgz"][0].startswith("https://mirror.example/")


def test_htaccess_grouped_file_names_each_redirect_to_their_own_url() -> None:
    # Two directories on two hosts, so the file names fall into four groups
    artifacts = [
        _artifact(
            f"apache-x-1.0.0-{tail}",
            f"https://mirror.example/x/{directory}/apache-x-1.0.0-{tail}?action=download",
            signature_path=f"apache-x-1.0.0-{tail}.asc",
            signature_url=f"https://downloads.apache.org/x/{directory}/apache-x-1.0.0-{tail}.asc",
        )
        for directory, tail in (("bin", "bin.zip"), ("bin", "bin.tar.gz"), ("src", "src.zip"), ("src", "src.tar.gz"))
    ]
    expected = {}
    for artifact in artifacts:
        expected[f"file_name={artifact.artifact_path}"] = (artifact.artifact_url, 302)
        expected[f"file_name={artifact.signature_path}"] = (artifact.signature_url, 302)

    htaccess = catalog_site._release_htaccess(_version(artifacts), "x", "x")

    assert htaccess is not None
    redirects = _redirects(htaccess)
    assert {key: value for key, value in redirects.items() if key.startswith("file_name=")} == expected
    assert htaccess.count("file_name=") == 4


def test_htaccess_long_lists_of_file_names_are_split_across_conditions(monkeypatch) -> None:
    monkeypatch.setattr(catalog_site, "_HTACCESS_VALUES_LENGTH", 40)
    artifacts = [_artifact(f"x-1.0.0-{n}.zip", f"https://mirror.example/x/x-1.0.0-{n}.zip") for n in range(9)]

    htaccess = catalog_site._release_htaccess(_version(artifacts), "x", "x")

    assert htaccess is not None
    assert htaccess.count("file_name=") > 1
    redirects = _redirects(htaccess)
    for artifact in artifacts:
        assert redirects[f"file_name={artifact.artifact_path}"] == (artifact.artifact_url, 302)


def test_htaccess_writes_an_encoded_url_so_apache_reads_it_literally() -> None:
    # Bare, Apache reads the %20 as backreference 2 and a 0, and the redirect loses the space
    version = _version(
        [
            _artifact("Slide 2.0 Tomcat.tar.gz", "https://archive.apache.org/dist/x/Slide%202.0%20Tomcat.tar.gz"),
            _artifact("odd.zip", "https://archive.apache.org/dist/x/one%20off/renamed.zip"),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert '"https://archive.apache.org/dist/x/one\\%20off/renamed.zip"' in htaccess
    redirects = _redirects(htaccess)
    assert redirects["file_name=Slide%202.0%20Tomcat.tar.gz"] == (
        "https://archive.apache.org/dist/x/Slide%202.0%20Tomcat.tar.gz",
        301,
    )
    assert redirects["file_name=odd.zip"] == ("https://archive.apache.org/dist/x/one%20off/renamed.zip", 301)


def test_htaccess_keeps_the_first_url_when_a_file_name_repeats() -> None:
    version = _version(
        [
            _artifact("x-1.0.0.zip", "https://mirror.example/x/first/x-1.0.0.zip"),
            _artifact("x-1.0.0.zip", "https://mirror.example/x/second/x-1.0.0.zip"),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert _redirects(htaccess)["file_name=x-1.0.0.zip"] == ("https://mirror.example/x/first/x-1.0.0.zip", 302)
    assert "second" not in htaccess


def test_htaccess_omits_companion_files_that_are_absent() -> None:
    # An artifact with a signature but no checksum or SBOM gets file_name rules for just the two.
    version = _version(
        [
            _artifact(
                "apache-x-1.0.0-src.tgz",
                "https://mirror.example/x/apache-x-1.0.0-src.tgz?action=download",
                signature_path="apache-x-1.0.0-src.tgz.asc",
                signature_url="https://downloads.apache.org/x/apache-x-1.0.0-src.tgz.asc",
            )
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert ".asc" in htaccess
    assert ".sha512" not in htaccess
    # RewriteEngine, file_name pairs for the artifact and its signature, plus a subpath and an
    # ext pair for the artifact
    assert len(htaccess.splitlines()) == 9


def test_htaccess_skips_artifacts_that_are_not_downloadable() -> None:
    version = _version(
        [
            _artifact("apache-x-1.0.0-src.tgz", "https://mirror.example/x/apache-x-1.0.0-src.tgz?action=download"),
            _artifact("apache-x-1.0.0-unpublished.tgz", None),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert "unpublished" not in htaccess
    # RewriteEngine, then the surviving artifact's file_name, subpath and ext pairs
    assert len(htaccess.splitlines()) == 7


def test_htaccess_is_omitted_when_nothing_is_downloadable() -> None:
    version = _version([_artifact("apache-x-1.0.0-src.tgz", None)])

    assert catalog_site._release_htaccess(version, "x", "x") is None


def test_htaccess_redirect_is_temporary_for_the_mirror_and_permanent_for_the_archive() -> None:
    # closer.lua is a mirror redirector that mustn't be cached as canonical (302); an
    # archive.apache.org URL is a permanent home (301). The status keys off the target host.
    version = _version(
        [
            _artifact(
                "live-1.0.0-src.tgz", "https://www.apache.org/dyn/closer.lua/x/live-1.0.0-src.tgz?action=download"
            ),
            _artifact("old-1.0.0-src.tgz", "https://archive.apache.org/dist/x/old-1.0.0-src.tgz"),
        ]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    rules = [line for line in htaccess.splitlines() if line.startswith("RewriteRule")]
    live = next(line for line in rules if "live-1.0.0" in line)
    old = next(line for line in rules if "old-1.0.0" in line)
    assert "[R=302,NE,L]" in live
    assert "[R=301,NE,L]" in old


def test_htaccess_percent_encodes_and_escapes_the_file_name_value() -> None:
    # The file_name value arrives percent-encoded in the query string (a C# hash as %23),
    # and it's a PCRE pattern, so its dots must not read as wildcards.
    version = _version(
        [_artifact("mono-2.10.0-C#.zip", "https://mirror.example/x/mono-2.10.0-C%23.zip?action=download")]
    )

    htaccess = catalog_site._release_htaccess(version, "x", "x")

    assert htaccess is not None
    assert "file_name=mono\\-2\\.10\\.0\\-C%23\\.zip(&|$)" in htaccess


async def test_write_htaccess_lands_the_dotfile_on_disk(tmp_path) -> None:
    # .htaccess is a dotfile, which StatePath's validating join refuses; the write must drop
    # to the raw OS path. This guards the file reaching disk, not just the generated string.
    version = _version(
        [_artifact("apache-x-1.0.0-src.tgz", "https://mirror.example/x/apache-x-1.0.0-src.tgz?action=download")]
    )

    await catalog_site._write_htaccess(safe.StatePath(tmp_path), catalog_site._release_htaccess(version, "x", "x"))

    written = tmp_path / ".htaccess"
    assert written.is_file()
    assert written.read_text().startswith("RewriteEngine On")


async def test_write_htaccess_writes_nothing_when_no_artifact_is_downloadable(tmp_path) -> None:
    version = _version([_artifact("apache-x-1.0.0-src.tgz", None)])

    await catalog_site._write_htaccess(safe.StatePath(tmp_path), catalog_site._release_htaccess(version, "x", "x"))

    assert not (tmp_path / ".htaccess").exists()


async def test_write_htaccess_removes_a_stale_file_when_there_is_nothing_to_write(tmp_path) -> None:
    (tmp_path / ".htaccess").write_text("RewriteEngine On\n")

    await catalog_site._write_htaccess(safe.StatePath(tmp_path), None)

    assert not (tmp_path / ".htaccess").exists()


async def test_linked_projects_point_each_way_and_skip_a_missing_one(monkeypatch) -> None:
    committee = sql.Committee(key="example", name="Example")
    projects = {key: sql.Project(key=key, name=f"Apache {key.title()}", committee=committee) for key in ("old", "new")}
    monkeypatch.setattr(registry, "PROJECT_SUCCESSORS", {"gone": "new", "old": "new"})
    data = mock.Mock()
    data.project = lambda key: mock.Mock(get=mock.AsyncMock(return_value=projects.get(key)))

    assert await catalog_site._linked_projects(data, "old") == ([], [projects["new"]])
    earlier, later = await catalog_site._linked_projects(data, "new")
    assert (earlier, later) == ([projects["old"]], [])

    template = catalog_site._ENVIRONMENT.get_template("_linked_projects.html")
    html = catalog_site._render(template, earlier_projects=earlier, later_projects=later, root="../")
    assert html == (
        '<p>Earlier releases are listed under <a href="../old/index.html">Apache Old</a> (Example committee).</p>\n'
    )


def test_project_htaccess_redirects_latest_to_the_newest_release() -> None:
    # Versions arrive newest first, so the first current release is the one @latest means
    versions = [_version([], "2.0.0"), _version([], "1.0.0")]

    htaccess = catalog_site._project_htaccess("x", versions)

    assert htaccess == 'RewriteEngine On\nRewriteRule "^latest/(.*)$" "/x/2.0.0/$1" [R=302,NE,L]\n'


def test_project_htaccess_prefers_a_current_release_over_a_newer_archived_one() -> None:
    archived = _version([], "3.0.0").model_copy(update={"status": "archived"})

    htaccess = catalog_site._project_htaccess("x", [archived, _version([], "2.0.0")])

    assert htaccess is not None
    assert '"/x/2.0.0/$1"' in htaccess


def test_project_htaccess_falls_back_to_the_newest_archived_release() -> None:
    versions = [_version([], v).model_copy(update={"status": "archived"}) for v in ("2.0.0", "1.0.0")]

    htaccess = catalog_site._project_htaccess("x", versions)

    assert htaccess is not None
    assert '"/x/2.0.0/$1"' in htaccess


def test_project_htaccess_is_omitted_without_releases_or_when_one_is_called_latest() -> None:
    assert catalog_site._project_htaccess("x", []) is None
    assert catalog_site._project_htaccess("x", [_version([], "2.0.0"), _version([], "latest")]) is None


def _committee(key: str = "example", name: str | None = "Example", *, is_podling: bool = False) -> sql.Committee:
    return sql.Committee(key=key, name=name, is_podling=is_podling)


def _project(committee: sql.Committee, **overrides) -> sql.Project:
    project = sql.Project(
        key="example",
        name="Apache Example",
        created=datetime.datetime(2012, 3, 26, 9, 0, tzinfo=datetime.UTC),
    )
    for field, value in overrides.items():
        setattr(project, field, value)
    project.committee = committee
    return project


def _committee_with_project(key: str, name: str, *, is_podling: bool) -> sql.Committee:
    committee = _committee(key=key, name=name, is_podling=is_podling)
    committee.projects = [_project(committee, key=key, name=f"Apache {name}")]
    return committee


def test_project_releases_entry_maps_the_project_fields() -> None:
    committee = _committee()
    project = _project(
        committee,
        description="An example project",
        short_description="An example",
        categories="data,storage",
        programming_languages="Java",
        homepage="https://example.apache.org/",
        download_page="https://example.apache.org/download",
        bug_database="https://issues.apache.org/jira/browse/EXAMPLE",
        mailing_lists="https://example.apache.org/mailing-lists",
        repositories=["https://github.com/apache/example.git"],
    )
    releases = [
        catalog_site._ReleaseSummary("2.0.0", datetime.datetime(2024, 8, 12, 10, 0, tzinfo=datetime.UTC)),
        catalog_site._ReleaseSummary("1.0.0", datetime.datetime(2022, 11, 1, 10, 0, tzinfo=datetime.UTC)),
    ]

    entry = catalog_site._project_releases_entry(project, committee, releases)

    assert entry["name"] == "Apache Example"
    assert entry["pmc"] == "example"
    assert entry["license"] == "https://www.apache.org/licenses/LICENSE-2.0.txt"
    assert entry["description"] == "An example project"
    assert entry["shortdesc"] == "An example"
    assert entry["repository"] == ["https://github.com/apache/example.git"]
    assert entry["category"] == ["data", "storage"]
    assert entry["programming-language"] == ["Java"]
    assert entry["homepage"] == "https://example.apache.org/"
    assert entry["download-page"] == "https://example.apache.org/download"
    assert entry["bug-database"] == "https://issues.apache.org/jira/browse/EXAMPLE"
    assert entry["mailing-list"] == "https://example.apache.org/mailing-lists"
    # Project-level "created" is the project's date, formatted as a day.
    assert entry["created"] == "2012-03-26"
    # Release-level dates are real too.
    assert entry["release"] == [
        {"name": "Apache Example", "revision": "2.0.0", "created": "2024-08-12"},
        {"name": "Apache Example", "revision": "1.0.0", "created": "2022-11-01"},
    ]


def test_project_releases_entry_leaves_out_fields_the_project_does_not_hold() -> None:
    committee = _committee()
    project = _project(committee)

    entry = catalog_site._project_releases_entry(project, committee, [])

    # The always-present fields stay (created included - project.created is never null);
    # the absent ones are left out rather than sent as null.
    assert set(entry) == {"name", "pmc", "license", "maintainer", "status", "release", "created"}
    assert entry["release"] == []


def test_project_releases_entry_carries_the_project_status() -> None:
    committee = _committee()

    statuses = {
        status: catalog_site._project_releases_entry(_project(committee, status=status), committee, [])["status"]
        for status in sql.ProjectStatus
    }

    # Every status goes out under its own value
    assert statuses == {
        sql.ProjectStatus.ACTIVE: "active",
        sql.ProjectStatus.DORMANT: "dormant",
        sql.ProjectStatus.RETIRED: "retired",
        sql.ProjectStatus.STANDING: "standing",
    }


def test_project_releases_maintainer_is_the_committee_development_list() -> None:
    committee = _committee(key="airflow", name="Airflow")
    # A subproject keyed differently from its committee still points at the committee's list.
    subproject = _project(committee, key="airflow-providers-amazon", name="Apache Airflow Amazon Provider")

    entry = catalog_site._project_releases_entry(subproject, committee, [])

    assert entry["maintainer"] == [{"mbox": "mailto:dev@airflow.apache.org", "name": "Apache Airflow PMC"}]


def test_project_releases_maintainer_names_a_podling_ppmc() -> None:
    committee = _committee(key="example", name="Example", is_podling=True)

    maintainer = catalog_site._dev_list_maintainer(committee)

    assert maintainer == {"mbox": "mailto:dev@example.apache.org", "name": "Apache Example PPMC"}


def test_project_releases_maintainer_is_the_attic_for_a_retired_pmc() -> None:
    retired = _committee(key="petri", name="Petri")
    retired.is_archived = True
    attic = _committee(key="attic", name="Attic")

    # A stored vote list doesn't survive retirement either
    for committee, address in ((retired, "dev@petri.apache.org"), (retired, None), (attic, None)):
        maintainer = catalog_site._dev_list_maintainer(committee, address)
        assert maintainer == {"mbox": "mailto:general@attic.apache.org", "name": "Apache Attic PMC"}


def test_project_releases_maintainer_keeps_a_retired_podling_ppmc() -> None:
    committee = _committee(key="example", name="Example", is_podling=True)
    committee.is_archived = True

    maintainer = catalog_site._dev_list_maintainer(committee)

    assert maintainer == {"mbox": "mailto:dev@example.apache.org", "name": "Apache Example PPMC"}


def test_project_releases_maintainer_prefers_a_stored_committee_domain_dev_list() -> None:
    committee = _committee(key="db", name="DB")

    # A subproject-specific dev list on the committee's own domain is trusted over the bare
    # convention, which couldn't derive it.
    maintainer = catalog_site._dev_list_maintainer(committee, "jdo-dev@db.apache.org")

    assert maintainer == {"mbox": "mailto:jdo-dev@db.apache.org", "name": "Apache DB PMC"}


def test_project_releases_maintainer_falls_back_when_the_address_is_not_a_committee_dev_list() -> None:
    committee = _committee(key="tooling", name="Tooling")

    # Private and placeholder lists, and dev lists on another domain, are never published:
    # the convention stands in for all of them.
    for address in (
        "private@tooling.apache.org",
        "arbitrary@tooling.apache.org",
        "dev@apache.org",
        "dev@other.apache.org",
    ):
        maintainer = catalog_site._dev_list_maintainer(committee, address)
        assert maintainer["mbox"] == "mailto:dev@tooling.apache.org"


def test_project_releases_entry_carries_the_stored_vote_list_into_the_maintainer() -> None:
    committee = _committee(key="cordova", name="Cordova")
    project = _project(committee, key="cordova-android", name="Apache Cordova Android")

    entry = catalog_site._project_releases_entry(project, committee, [], "dev@cordova.apache.org")

    assert entry["maintainer"] == [{"mbox": "mailto:dev@cordova.apache.org", "name": "Apache Cordova PMC"}]


def test_release_entry_omits_the_date_when_a_release_is_undated() -> None:
    entry = catalog_site._release_entry("Apache Example", catalog_site._ReleaseSummary("1.0.0", None))

    assert entry == {"name": "Apache Example", "revision": "1.0.0"}


def test_project_releases_categories_split_into_a_list_and_drop_placeholders() -> None:
    # Split the same whether ATR stored them spaced or not.
    assert catalog_site._categories("data,storage") == ["data", "storage"]
    assert catalog_site._categories("mobile, library") == ["mobile", "library"]
    # Placeholder tokens the DOAP import left behind are dropped, empties too.
    assert catalog_site._categories("new_category, tooling") == ["tooling"]
    assert catalog_site._categories("no-tlp-doap") == []
    assert catalog_site._categories(None) == []


def test_project_releases_entry_lists_the_comma_fields() -> None:
    committee = _committee()
    project = _project(committee, categories="data,storage", programming_languages="c, python")

    entry = catalog_site._project_releases_entry(project, committee, [])

    assert entry["category"] == ["data", "storage"]
    assert entry["programming-language"] == ["c", "python"]


def test_project_releases_entry_leaves_out_a_category_that_is_only_a_placeholder() -> None:
    committee = _committee()
    project = _project(committee, categories="no-tlp-doap")

    entry = catalog_site._project_releases_entry(project, committee, [])

    assert "category" not in entry


def test_project_feed_leaves_out_projects_that_never_release() -> None:
    projects = {key: {"name": key} for key in ("ant", "comdev-community-development", "gump", "maven", "whimsy")}

    assert list(catalog_site._project_feed(projects)) == ["ant", "maven"]
    # The full set is left alone, since project.json is still written for each of them.
    assert len(projects) == 5


def test_release_feeds_split_podlings_out_and_sort_by_key() -> None:
    maven = _committee_with_project("maven", "Maven", is_podling=False)
    ant = _committee_with_project("ant", "Ant", is_podling=False)
    amoro = _committee_with_project("amoro", "Amoro", is_podling=True)
    tooling = _committee_with_project("tooling", "Tooling", is_podling=False)

    projects, podlings = catalog_site._release_feeds([maven, amoro, tooling, ant], {}, {})

    # Podlings are kept out of the project feed, the rest sorted by key. Tooling isn't a
    # PMC and has no projects.apache.org page, so it goes in neither feed.
    assert list(projects) == ["ant", "maven"]
    assert list(podlings) == ["amoro"]
    # The podling's maintainer names the PPMC and its own dev list.
    assert podlings["amoro"]["maintainer"] == [{"mbox": "mailto:dev@amoro.apache.org", "name": "Apache Amoro PPMC"}]


def _release(
    project_key: str,
    version: str,
    released: datetime.datetime | None,
    *,
    archived: datetime.datetime | None = None,
    is_archived: bool = False,
    phase: sql.ReleasePhase = sql.ReleasePhase.RELEASE,
    vote_thread_url: str | None = None,
    vote_started: datetime.datetime | None = None,
    vote_resolved: datetime.datetime | None = None,
    vote_early_reason: str | None = None,
    vote_mode: sql.VoteMode | None = None,
    current_vote_seq: int | None = None,
    expedited: bool = False,
) -> sql.Release:
    return sql.Release(
        key=f"{project_key}-{version}",
        project_key=project_key,
        version=version,
        phase=phase,
        created=released or datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC),
        released=released,
        archived=archived,
        is_archived=is_archived,
        vote_thread_url=vote_thread_url,
        vote_started=vote_started,
        vote_resolved=vote_resolved,
        vote_early_reason=vote_early_reason,
        vote_mode=vote_mode,
        current_vote_seq=current_vote_seq,
        expedited=expedited,
    )


def test_activity_document_gives_the_vote_thread_where_atr_holds_one() -> None:
    now = datetime.datetime(2026, 10, 22, 12, 0, tzinfo=datetime.UTC)
    day = datetime.timedelta(days=1)
    thread = "https://lists.apache.org/thread/abc123"
    releases = [
        _release("example", "2.0.0", now - 30 * day, archived=now - 5 * day, is_archived=True, vote_thread_url=thread),
        _release("example", "2.1.0", now - 20 * day),
    ]

    document = catalog_site._activity_document(_committee(), releases, now, managed_releases={("example", "2.0.0")})

    assert document["cap_policies"] == []
    assert document["releases"] == [
        {"date": "2026-10-02", "project": "example", "version": "2.1.0", "via_atr": False},
        {"date": "2026-09-22", "project": "example", "version": "2.0.0", "vote_thread_url": thread, "via_atr": True},
    ]
    assert document["archivals"] == [{"date": "2026-10-17", "project": "example", "version": "2.0.0"}]
    assert f"vote_thread_url: {thread}" in strictyaml.as_document(document, catalog_site._ACTIVITY_SCHEMA).as_yaml()


def test_activity_document_keeps_a_recent_release_that_has_since_been_archived() -> None:
    now = datetime.datetime(2026, 10, 22, 12, 0, tzinfo=datetime.UTC)
    day = datetime.timedelta(days=1)
    releases = [
        # Released and archived inside the window, so it is both a release and an archival
        _release("example", "2.0.0", now - 30 * day, archived=now - 5 * day, is_archived=True),
        # Released inside the window but archived without a date, so only a release
        _release("example", "2.1.0", now - 20 * day, is_archived=True),
    ]

    document = catalog_site._activity_document(_committee(), releases, now)

    assert document["cap_policies"] == []
    assert document["releases"] == [
        {"date": "2026-10-02", "project": "example", "version": "2.1.0", "via_atr": False},
        {"date": "2026-09-22", "project": "example", "version": "2.0.0", "via_atr": False},
    ]
    assert document["archivals"] == [{"date": "2026-10-17", "project": "example", "version": "2.0.0"}]


def test_activity_document_lists_current_releases_and_recent_archivals_newest_first() -> None:
    now = datetime.datetime(2026, 10, 22, 12, 0, tzinfo=datetime.UTC)
    committee = _committee()
    committee.projects = [_project(committee), _project(committee, key="example-sub", name="Apache Example Sub")]
    day = datetime.timedelta(days=1)
    releases = [
        _release("example", "1.0.0", datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)),
        _release("example", "2.0.0", datetime.datetime(2026, 9, 1, 15, tzinfo=datetime.UTC)),
        # The same day as 2.0.0 but earlier in it, so the two order on project and version
        _release("example-sub", "0.6.0", datetime.datetime(2026, 9, 1, 8, tzinfo=datetime.UTC)),
        # Undated, so it sinks below the dated ones
        _release("example", "0.1.0", None),
        # Archived within the window, dated on the archival rather than the release
        _release("example", "1.9.0", now - 400 * day, archived=now - 10 * day, is_archived=True),
        _release("example-sub", "0.5.0", now - 300 * day, archived=now - 5 * day, is_archived=True),
        # Archived too long ago, and archived without a date, are both left out
        _release("example", "1.7.0", now - 500 * day, archived=now - 91 * day, is_archived=True),
        _release("example", "1.6.0", now - 600 * day, is_archived=True),
        # Not a release yet
        _release("example", "3.0.0", None, phase=sql.ReleasePhase.RELEASE_CANDIDATE),
    ]

    document = catalog_site._activity_document(committee, releases, now)

    assert document["pmc"] == "example"
    assert document["name"] == "Example"
    assert document["generated"] == "2026-10-22"
    assert document["archived_since"] == "2026-07-24"
    assert document["cap_policies"] == []
    assert document["releases"] == [
        {"date": "2026-09-01", "project": "example", "version": "2.0.0", "via_atr": False},
        {"date": "2026-09-01", "project": "example-sub", "version": "0.6.0", "via_atr": False},
        {"date": "2024-01-01", "project": "example", "version": "1.0.0", "via_atr": False},
        {"project": "example", "version": "0.1.0", "via_atr": False},
    ]
    assert document["archivals"] == [
        {"date": "2026-10-17", "project": "example-sub", "version": "0.5.0"},
        {"date": "2026-10-12", "project": "example", "version": "1.9.0"},
    ]


def test_activity_document_omits_private_vote_details() -> None:
    now = datetime.datetime(2026, 10, 22, 12, tzinfo=datetime.UTC)
    release = _release(
        "example",
        "2.0.0",
        now,
        expedited=True,
        vote_started=now - datetime.timedelta(hours=12),
        vote_resolved=now,
        vote_mode=sql.VoteMode.TRUSTED,
        current_vote_seq=1,
        vote_early_reason="Private reason",
    )
    document = catalog_site._activity_document(
        _committee(),
        [release],
        now,
        vote_durations={("example", "2.0.0"): 72},
        ballots={release.key: [sql.BallotPaper(choice=sql.VoteChoice.YES, is_binding_at_cast=True)]},
    )
    assert document["releases"] == [{"date": "2026-10-22", "project": "example", "version": "2.0.0", "via_atr": True}]


def test_activity_document_omits_reverted_cap_policy() -> None:
    now = datetime.datetime(2026, 10, 22, tzinfo=datetime.UTC)
    committee = _committee()
    committee.vote_mode = sql.VoteMode.EMAIL
    approvals = [
        sql.ApprovalRequest(
            committee_key=committee.key, action=action, status=sql.ApprovalStatus.COMPLETED, resolved_at=day
        )
        for action, day in (
            (sql.ApprovalAction.TRUSTED_VOTING, now - datetime.timedelta(days=1)),
            (sql.ApprovalAction.EMAIL_VOTING, now),
        )
    ]
    assert catalog_site._activity_document(committee, [], now, cap_approvals=approvals)["cap_policies"] == []


def test_activity_document_renders_vote_and_active_cap_policy() -> None:
    now = datetime.datetime(2026, 10, 22, 12, tzinfo=datetime.UTC)
    committee = _committee()
    committee.vote_mode = sql.VoteMode.TRUSTED
    committee.automatic_vote_resolution = True
    approvals = [
        sql.ApprovalRequest(
            id=number,
            committee_key=committee.key,
            project_key=project,
            action=sql.ApprovalAction.TRUSTED_VOTING,
            status=sql.ApprovalStatus.COMPLETED,
            resolved_at=now - datetime.timedelta(days=10),
            permalink=f"https://example.org/cap/{number}",
        )
        for number, project in [(2, None), (1, None), (3, "example")]
    ]
    release = _release(
        "example",
        "2.0.0",
        now,
        vote_started=now - datetime.timedelta(hours=24, minutes=22),
        vote_resolved=now,
        vote_mode=sql.VoteMode.TRUSTED,
        current_vote_seq=1,
        vote_early_reason="All members voted",
    )
    document = catalog_site._activity_document(
        committee,
        [release],
        now,
        vote_durations={("example", "2.0.0"): 72},
        ballots={
            release.key: [
                sql.BallotPaper(choice=sql.VoteChoice.YES, is_binding_at_cast=True),
                sql.BallotPaper(choice=sql.VoteChoice.NO, is_binding_at_cast=False),
                sql.BallotPaper(choice=sql.VoteChoice.ABSTAIN, is_binding_at_cast=True),
            ]
        },
        cap_approvals=approvals,
    )
    yaml = strictyaml.as_document(document, catalog_site._ACTIVITY_SCHEMA).as_yaml()
    for rendered in (json.loads(json.dumps(document)), strictyaml.load(yaml, catalog_site._ACTIVITY_SCHEMA).data):
        assert rendered["releases"] == [
            {
                "date": "2026-10-22",
                "project": "example",
                "version": "2.0.0",
                "via_atr": True,
                "configured_duration_hours": 72,
                "actual_duration_hours": 24.4,
                "binding_votes": {"yes": 1, "no": 0, "abstain": 1},
                "early_reason": "All members voted",
            }
        ]
        assert rendered["cap_policies"] == [
            {"action": "trusted voting", "approved": "2026-10-12", "permalink": "https://example.org/cap/2"}
        ]


def test_activity_document_with_nothing_to_report_still_has_its_header() -> None:
    now = datetime.datetime(2026, 10, 22, 12, 0, tzinfo=datetime.UTC)

    document = catalog_site._activity_document(_committee(), [], now)

    assert document["cap_policies"] == []
    assert document["releases"] == []
    assert document["archivals"] == []
