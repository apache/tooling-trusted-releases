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

import unittest.mock as mock
from types import SimpleNamespace
from typing import Final

import pytest

import atr.models.safe as safe
import atr.svn.catalog as catalog
import atr.svn.dist_rules as dist_rules

_RELEASED = catalog.sql.ReleasePhase.RELEASE


def _changed(**paths: str) -> dict[str, dict[str, str]]:
    # A svnpubsub-style changed map: path -> {"flags": ...}. Dir paths carry a trailing slash,
    # so the caller writes the layout as it comes off the wire
    return {path.replace("__", "/"): {"flags": flags} for path, flags in paths.items()}


class _Query:
    def __init__(self, result: object) -> None:
        self._result = result

    async def all(self) -> list[object]:
        return [] if (self._result is None) else [self._result]

    async def get(self) -> object:
        return self._result

    def where(self, *_args: object) -> _Query:
        return self


def _data_returning(artifact: object) -> mock.MagicMock:
    data = mock.MagicMock()
    data.artifact = mock.MagicMock(return_value=_Query(artifact))
    return data


async def _removed_file(
    data: mock.MagicMock, directory: str, name: str
) -> tuple[safe.ProjectKey, safe.VersionKey, str] | None:
    # Resolve that one file going, with nothing else deleted in the commit
    return await catalog._resolve_removed_file(data, directory, name, set(), {(directory, name)})


def _source(release_record: object, directory: str, name: str) -> SimpleNamespace:
    # A release's only source row, as the artifacts table holds it
    return SimpleNamespace(
        release=release_record,
        classification=catalog.classify.FileType.SOURCE.value,
        download_path_suffix=directory,
        artifact_path=name,
    )


# The structural pass collects deleted artifact files by directory and name, without deciding
# source from binary - that is the artifacts table's job at resolve time


def test_a_deleted_artifact_file_is_collected_by_directory_and_name() -> None:
    changes = catalog._structural_changes(
        dist_rules.empty(), _changed(**{"release__tomcat__apache-tomcat-1.4.3.tar.gz": "D "})
    )
    assert ("tomcat", "apache-tomcat-1.4.3.tar.gz") in changes.removed_files


def test_a_deleted_nested_artifact_file_keeps_its_full_directory() -> None:
    changes = catalog._structural_changes(
        dist_rules.empty(), _changed(**{"release__httpd__2.4.63__httpd-2.4.63.tar.gz": "D "})
    )
    assert ("httpd/2.4.63", "httpd-2.4.63.tar.gz") in changes.removed_files


def test_a_deleted_companion_is_not_collected() -> None:
    # A signature or checksum has no artifacts-table row of its own, so it never resolves
    changes = catalog._structural_changes(
        dist_rules.empty(), _changed(**{"release__tomcat__apache-tomcat-1.4.3.tar.gz.asc": "D "})
    )
    assert changes.removed_files == []


def test_a_deleted_binary_is_collected_and_filtered_later() -> None:
    # A binary is a real artifact file, so the structural pass keeps it; whether it retires the
    # release is decided at resolve time from its stored classification
    changes = catalog._structural_changes(
        dist_rules.empty(), _changed(**{"release__tomcat__apache-tomcat-1.4.3-bin.zip": "D "})
    )
    assert ("tomcat", "apache-tomcat-1.4.3-bin.zip") in changes.removed_files


def test_a_whole_version_directory_deletion_is_a_removed_directory_not_a_file() -> None:
    changes = catalog._structural_changes(dist_rules.empty(), _changed(**{"release__httpd__2.4.63__": "D "}))
    assert changes.removed_dirs == {"httpd/2.4.63"}
    assert changes.removed_files == []


def test_a_deleted_directory_with_no_version_is_not_collected() -> None:
    # A product's or a podling's whole area going says nothing about any one release
    changes = catalog._structural_changes(dist_rules.empty(), _changed(**{"release__incubator__asyncband__": "D "}))
    assert changes.removed_dirs == set()


# The resolve pass looks each deleted file up in the artifacts table


@pytest.mark.asyncio
async def test_deleting_a_source_of_a_live_release_resolves_to_that_release() -> None:
    release_record = SimpleNamespace(
        key="tomcat-1.4.3", project_key="tomcat", version="1.4.3", is_archived=False, phase=_RELEASED
    )
    data = _data_returning(_source(release_record, "tomcat", "apache-tomcat-1.4.3.tar.gz"))
    resolved = await _removed_file(data, "tomcat", "apache-tomcat-1.4.3.tar.gz")
    assert resolved is not None
    project_key, version_key, release_key = resolved
    assert (str(project_key), str(version_key), release_key) == ("tomcat", "1.4.3", "tomcat-1.4.3")


@pytest.mark.asyncio
async def test_deleting_a_source_of_an_already_archived_release_is_a_no_op() -> None:
    release_record = SimpleNamespace(
        key="tomcat-1.4.3", project_key="tomcat", version="1.4.3", is_archived=True, phase=_RELEASED
    )
    data = _data_returning(_source(release_record, "tomcat", "apache-tomcat-1.4.3.tar.gz"))
    assert await _removed_file(data, "tomcat", "apache-tomcat-1.4.3.tar.gz") is None


@pytest.mark.asyncio
async def test_deleting_a_source_of_a_release_awaiting_announcement_is_flagged_and_left(monkeypatch) -> None:
    # ATR published the file but the release isn't announced, so there's nothing to archive
    release_record = SimpleNamespace(
        key="storm-3.2.0",
        project_key="storm",
        version="3.2.0",
        is_archived=False,
        phase=catalog.sql.ReleasePhase.RELEASE_PREVIEW,
    )
    data = _data_returning(_source(release_record, "storm", "apache-storm-3.2.0-src.tar.gz"))
    warning = mock.MagicMock()
    monkeypatch.setattr(catalog.log, "warning", warning)
    assert await _removed_file(data, "storm", "apache-storm-3.2.0-src.tar.gz") is None
    assert data.artifact.call_args.kwargs["_unannounced"] is True
    assert "storm-3.2.0" in warning.call_args.args[0]


@pytest.mark.asyncio
async def test_deleting_a_file_with_no_catalogued_source_row_is_a_no_op() -> None:
    # No source-classified artifact matches, e.g. a binary deletion or an uncatalogued file
    data = _data_returning(None)
    assert await _removed_file(data, "tomcat", "apache-tomcat-1.4.3-bin.zip") is None


@pytest.mark.asyncio
async def test_a_source_deleted_for_a_release_republished_in_the_same_commit_is_not_archived(monkeypatch) -> None:
    monkeypatch.setattr(
        catalog,
        "_resolve_removed_file",
        mock.AsyncMock(return_value=(safe.ProjectKey("foo"), safe.VersionKey("1.2.0"), "foo-1.2.0")),
    )
    monkeypatch.setattr(catalog, "_published_release_keys", mock.AsyncMock(return_value={"foo-1.2.0"}))
    _releases, _supersessions, archives, _held, _extensions = await catalog._resolve_changes(
        dist_rules.empty(),
        mock.MagicMock(),
        added={},
        removed_dirs=set(),
        removed_files=[("foo/1.2.0", "foo-1.2.0.tar.gz")],
    )
    assert archives == []


@pytest.mark.asyncio
async def test_a_source_deleted_for_a_release_not_republished_is_archived(monkeypatch) -> None:
    monkeypatch.setattr(
        catalog,
        "_resolve_removed_file",
        mock.AsyncMock(return_value=(safe.ProjectKey("foo"), safe.VersionKey("1.2.0"), "foo-1.2.0")),
    )
    monkeypatch.setattr(catalog, "_published_release_keys", mock.AsyncMock(return_value=set()))
    _releases, _supersessions, archives, _held, _extensions = await catalog._resolve_changes(
        dist_rules.empty(),
        mock.MagicMock(),
        added={},
        removed_dirs=set(),
        removed_files=[("foo/1.2.0", "foo-1.2.0.tar.gz")],
    )
    assert [(str(p), str(v)) for p, v in archives] == [("foo", "1.2.0")]


@pytest.mark.asyncio
async def test_the_same_release_is_only_archived_once_across_several_deleted_sources(monkeypatch) -> None:
    monkeypatch.setattr(
        catalog,
        "_resolve_removed_file",
        mock.AsyncMock(return_value=(safe.ProjectKey("foo"), safe.VersionKey("1.2.0"), "foo-1.2.0")),
    )
    monkeypatch.setattr(catalog, "_published_release_keys", mock.AsyncMock(return_value=set()))
    _releases, _supersessions, archives, _held, _extensions = await catalog._resolve_changes(
        dist_rules.empty(),
        mock.MagicMock(),
        added={},
        removed_dirs=set(),
        removed_files=[("foo/1.2.0", "foo-1.2.0-src.tar.gz"), ("foo/1.2.0", "foo-1.2.0-src.zip")],
    )
    assert len(archives) == 1


# A version directory added whole is listed from the repository, and its files have to key the same
# way as files a commit names, or one release catalogues twice under two versions


_INCUBATOR_FILES: Final[tuple[str, ...]] = (
    "apache-asyncband-0.7.3-incubating-src.tar.gz",
    "apache-asyncband-0.7.3-incubating-src.tar.gz.asc",
    "apache-asyncband-0.7.3-incubating-src.tar.gz.sha512",
)


@pytest.mark.asyncio
async def test_a_directory_whose_files_the_commit_names_is_catalogued_once(monkeypatch) -> None:
    # svn import reports the directory and every file in it, so there is nothing to list
    paths = {"release__incubator__asyncband__0.7.3__": "A "}
    paths.update({f"release__incubator__asyncband__0.7.3__{name}": "A " for name in _INCUBATOR_FILES})
    list_files = mock.AsyncMock(return_value=list(_INCUBATOR_FILES))
    monkeypatch.setattr(catalog.svn, "list_files", list_files)
    changes = catalog._structural_changes(dist_rules.empty(), _changed(**paths))
    await catalog._expand_copied(dist_rules.empty(), changes.copied, changes.added)
    list_files.assert_not_awaited()
    assert list(changes.added) == [("asyncband", None, "0.7.3-incubating")]
    assert len(changes.added[("asyncband", None, "0.7.3-incubating")].files) == 3


@pytest.mark.asyncio
async def test_a_copied_directory_keys_its_files_like_named_ones(monkeypatch) -> None:
    # svn cp reports only the directory; its listed files still refine its version by filename
    monkeypatch.setattr(catalog.svn, "list_files", mock.AsyncMock(return_value=list(_INCUBATOR_FILES)))
    changes = catalog._structural_changes(
        dist_rules.empty(), _changed(**{"release__incubator__asyncband__0.7.3__": "A "})
    )
    await catalog._expand_copied(dist_rules.empty(), changes.copied, changes.added)
    assert list(changes.added) == [("asyncband", None, "0.7.3-incubating")]
    bundle = changes.added[("asyncband", None, "0.7.3-incubating")]
    assert {(dirpath, name) for dirpath, name, _ in bundle.files} == {
        ("incubator/asyncband/0.7.3", name) for name in _INCUBATOR_FILES
    }


# Resolving an added release decides whether it reaches catalogue_release at all


def _data_for_release(project: object, existing: object) -> mock.MagicMock:
    data = mock.MagicMock()
    data.project = mock.MagicMock(return_value=_Query(project))
    data.release = mock.MagicMock(return_value=_Query(existing))
    data.artifact = mock.MagicMock(return_value=_Query(None))
    return data


def _existing(phase: object, is_archived: bool) -> SimpleNamespace:
    # The catalogued release _source_bundle's files belong to
    return SimpleNamespace(key="skywalking-banyandb-0.11.0", version="0.11.0", phase=phase, is_archived=is_archived)


def _source_bundle() -> catalog._ReleaseFiles:
    bundle = catalog._ReleaseFiles("skywalking", "banyandb", "0.11.0")
    bundle.files.append(("skywalking/banyandb/0.11.0", "banyandb-0.11.0-src.tar.gz", catalog.classify.FileType.SOURCE))
    bundle.has_source = True
    return bundle


@pytest.mark.asyncio
async def test_republishing_an_archived_release_resolves_to_a_restore() -> None:
    # An archived version seen back in dist has to reach catalogue_release, which restores it;
    # resolution must not skip it the way it skips a version that is still current
    project = SimpleNamespace(key="skywalking-banyandb", committee_key="skywalking")
    archived = _existing(catalog.sql.ReleasePhase.RELEASE, is_archived=True)
    data = _data_for_release(project, archived)
    resolution = await catalog._resolve_release(dist_rules.empty(), data, _source_bundle())
    assert resolution.supersede is None
    assert resolution.catalogue is not None
    project_key, version_key, _artifacts = resolution.catalogue
    assert (str(project_key), str(version_key)) == ("skywalking-banyandb", "0.11.0")


@pytest.mark.asyncio
async def test_a_published_release_awaiting_announcement_is_left_alone() -> None:
    # A preview has passed its vote and expects its files on dist, so seeing them there is neither
    # a new release to catalogue nor a reason to supersede it
    project = SimpleNamespace(key="skywalking-banyandb", committee_key="skywalking")
    preview = _existing(catalog.sql.ReleasePhase.RELEASE_PREVIEW, is_archived=False)
    data = _data_for_release(project, preview)
    resolution = await catalog._resolve_release(dist_rules.empty(), data, _source_bundle())
    assert resolution == catalog._ReleaseResolution(None, None)


@pytest.mark.asyncio
async def test_republishing_a_current_release_stays_a_no_op() -> None:
    project = SimpleNamespace(key="skywalking-banyandb", committee_key="skywalking")
    current = _existing(catalog.sql.ReleasePhase.RELEASE, is_archived=False)
    data = _data_for_release(project, current)
    resolution = await catalog._resolve_release(dist_rules.empty(), data, _source_bundle())
    assert (resolution.catalogue, resolution.supersede, resolution.hold) == (None, None, None)
    assert resolution.extend is not None
    assert [artifact.artifact_path for artifact in resolution.extend.artifacts] == ["banyandb-0.11.0-src.tar.gz"]


# ATR's own publishes carry the asf:tool=atr revprop, so the watcher skips them rather than
# re-cataloguing a managed release the publish already recorded


@pytest.mark.asyncio
async def test_a_commit_with_no_revision_is_treated_as_external() -> None:
    # Nothing to look a revprop up against, so it can't be recognised as ours - catalogue it
    assert await catalog._committed_by_atr(None) is False


@pytest.mark.asyncio
async def test_a_commit_carrying_the_atr_tool_revprop_is_recognised_as_ours(monkeypatch) -> None:
    committed_by_atr = mock.AsyncMock(return_value=True)
    monkeypatch.setattr(catalog.svn, "committed_by_atr", committed_by_atr)
    assert await catalog._committed_by_atr(87431) is True
    # The publish credentials can't read revprops, so the lookup has to go to the public dist root
    committed_by_atr.assert_awaited_once_with(f"{catalog.constants.SVN_DIST_ROOT_URL}/release/", "87431")


@pytest.mark.asyncio
async def test_a_revprop_read_failure_catalogues_rather_than_drops(monkeypatch) -> None:
    # A dropped release can't be recovered but a duplicate can, so a failed lookup falls to cataloguing
    monkeypatch.setattr(catalog.svn, "committed_by_atr", mock.AsyncMock(side_effect=RuntimeError("svn unreachable")))
    assert await catalog._committed_by_atr(87431) is False


@pytest.mark.asyncio
async def test_an_svn_error_reading_the_revprop_catalogues_rather_than_drops(monkeypatch) -> None:
    error = catalog.svn.CommandExecutionError(1, "svn: E175013: Access to '/repos/dist/!svn/rev/87431' forbidden")
    monkeypatch.setattr(catalog.svn, "committed_by_atr", mock.AsyncMock(side_effect=error))
    assert await catalog._committed_by_atr(87431) is False


class _ProjectQuery:
    def __init__(self, by_key: dict[str, object], committee_projects: list[object]) -> None:
        self._by_key = by_key
        self._committee_projects = committee_projects
        self._key: str | None = None

    def __call__(self, key: str | None = None, **_kwargs: object) -> _ProjectQuery:
        self._key = key
        return self

    async def all(self) -> list[object]:
        return self._committee_projects

    async def get(self) -> object:
        return self._by_key.get(self._key) if (self._key is not None) else None


def _data_with_projects(by_key: dict[str, object], committee_projects: list[object]) -> mock.MagicMock:
    data = mock.MagicMock()
    data.project = _ProjectQuery(by_key, committee_projects)
    data.release = mock.MagicMock(return_value=_Query(None))
    return data


@pytest.mark.asyncio
async def test_a_top_level_release_falls_back_to_the_committees_only_project() -> None:
    project = SimpleNamespace(key="trafficserver-traffic-server")
    data = _data_with_projects({}, [project])
    assert await catalog._resolve_project(dist_rules.empty(), data, "trafficserver", None, "9.2.0") is project


@pytest.mark.asyncio
async def test_a_top_level_release_under_a_committee_with_several_projects_stays_unresolved() -> None:
    data = _data_with_projects({}, [SimpleNamespace(key="streams-examples"), SimpleNamespace(key="streams-master")])
    assert await catalog._resolve_project(dist_rules.empty(), data, "streams", None, "0.1.0") is None


@pytest.mark.asyncio
async def test_the_incubator_top_level_never_falls_back_to_a_project() -> None:
    data = _data_with_projects({}, [SimpleNamespace(key="incubator-pouchdb")])
    assert await catalog._resolve_project(dist_rules.empty(), data, "incubator", None, "1.0.0") is None


@pytest.mark.asyncio
async def test_an_exact_key_match_wins_over_the_fallback() -> None:
    exact = SimpleNamespace(key="tomcat", committee_key="tomcat")
    data = _data_with_projects({"tomcat": exact}, [SimpleNamespace(key="tomcat-taglibs")])
    assert await catalog._resolve_project(dist_rules.empty(), data, "tomcat", None, "1.4.3") is exact
