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
import unittest.mock as mock
from collections.abc import AsyncIterator
from typing import Final

import pytest
import sqlalchemy
import sqlalchemy.event
import sqlalchemy.ext.asyncio
import sqlalchemy.pool
import sqlmodel

import atr.classify as classify
import atr.db as db
import atr.models.sql as sql
import atr.svn.catalog as catalog
import atr.svn.dist_rules as dist_rules

# A deleted version directory is resolved from the artifacts table, which records where each
# release's files sit. The path alone can't say: the release may be filed under a project the dir
# doesn't name, at a version only its filenames carried, or beside another release (#1949)

_SOURCE: Final[str] = classify.FileType.SOURCE.value
_BINARY: Final[str] = classify.FileType.BINARY.value


@pytest.fixture
async def sessionmaker() -> AsyncIterator[sqlalchemy.ext.asyncio.async_sessionmaker[db.Session]]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )

    @sqlalchemy.event.listens_for(engine.sync_engine, "connect")
    def _fk_on(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(sqlmodel.SQLModel.metadata.create_all)
    maker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    yield maker
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_release_filed_under_a_project_the_dir_does_not_name_is_found(sessionmaker) -> None:
    # DataFusion's releases from its time under Arrow sit in arrow/ but belong to datafusion
    async with sessionmaker() as data:
        await _project(data, "datafusion", "datafusion")
        await _release(data, "datafusion", "20.0.0", ("arrow/arrow-datafusion-20.0.0", "src.tar.gz", _SOURCE))
        retired = await _removed(data, "arrow/arrow-datafusion-20.0.0")
    assert retired == ["datafusion-20.0.0"]


@pytest.mark.asyncio
async def test_a_release_keyed_on_a_version_only_its_filename_carried_is_found(sessionmaker) -> None:
    # The dir says 11.0.0 and the catalogue, from the filename, 11.0.0-incubating
    async with sessionmaker() as data:
        await _project(data, "nuttx", "nuttx")
        await _release(data, "nuttx", "11.0.0-incubating", ("nuttx/11.0.0", "src.tar.gz", _SOURCE))
        retired = await _removed(data, "nuttx/11.0.0")
    assert retired == ["nuttx-11.0.0-incubating"]


@pytest.mark.asyncio
async def test_a_series_directory_retires_every_release_in_it(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "doris", "doris")
        await _release(data, "doris", "2.1.0", ("doris/2.1/2.1.0", "src.tar.gz", _SOURCE))
        await _release(data, "doris", "2.1.1", ("doris/2.1/2.1.1", "src.tar.gz", _SOURCE))
        await _release(data, "doris", "3.0.0", ("doris/3.0/3.0.0", "src.tar.gz", _SOURCE))
        retired = await _removed(data, "doris/2.1")
    assert retired == ["doris-2.1.0", "doris-2.1.1"]


@pytest.mark.asyncio
async def test_two_projects_shipped_in_one_directory_are_both_retired(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "guacamole-client", "guacamole")
        await _project(data, "guacamole-server", "guacamole")
        await _release(data, "guacamole-client", "1.6.0", ("guacamole/1.6.0/source", "client-src.tar.gz", _SOURCE))
        await _release(data, "guacamole-server", "1.6.0", ("guacamole/1.6.0/source", "server-src.tar.gz", _SOURCE))
        retired = await _removed(data, "guacamole/1.6.0")
    assert retired == ["guacamole-client-1.6.0", "guacamole-server-1.6.0"]


@pytest.mark.asyncio
async def test_a_directory_name_shared_by_a_longer_one_is_not_matched(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "httpd", "httpd")
        await _release(data, "httpd", "2.4.6", ("httpd/2.4.6", "src.tar.gz", _SOURCE))
        await _release(data, "httpd", "2.4.63", ("httpd/2.4.63", "src.tar.gz", _SOURCE))
        retired = await _removed(data, "httpd/2.4.6")
    assert retired == ["httpd-2.4.6"]


@pytest.mark.asyncio
async def test_a_release_with_a_source_elsewhere_on_dist_is_left(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "avro", "avro")
        await _release(
            data,
            "avro",
            "1.11.5",
            ("avro/avro-1.11.5/rust", "avro-rs.crate", _SOURCE),
            ("avro/stable", "avro-src.tar.gz", _SOURCE),
        )
        retired = await _removed(data, "avro/avro-1.11.5")
    assert retired == []


@pytest.mark.asyncio
async def test_binaries_left_behind_do_not_keep_a_release_current(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "juneau", "juneau")
        await _release(
            data,
            "juneau",
            "9.0.0",
            ("juneau/source/juneau-9.0.0", "src.zip", _SOURCE),
            ("juneau/binaries/juneau-9.0.0", "bin.zip", _BINARY),
        )
        retired = await _removed(data, "juneau/source/juneau-9.0.0")
    assert retired == ["juneau-9.0.0"]


@pytest.mark.asyncio
async def test_a_release_split_over_two_deleted_directories_is_retired_by_the_pair(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "freemarker", "freemarker")
        await _release(
            data,
            "freemarker",
            "2.3.34",
            ("freemarker/engine/2.3.34/source", "src.tar.gz", _SOURCE),
            ("freemarker/docs/2.3.34", "manual-src.tar.gz", _SOURCE),
        )
        alone = await _removed(data, "freemarker/engine/2.3.34")
        both = {"freemarker/engine/2.3.34", "freemarker/docs/2.3.34"}
        together = await catalog._resolve_removed_directory(data, "freemarker/engine/2.3.34", both, set())
        with_file = await catalog._resolve_removed_directory(
            data,
            "freemarker/engine/2.3.34",
            {"freemarker/engine/2.3.34"},
            {("freemarker/docs/2.3.34", "freemarker-2.3.34-manual-src.tar.gz")},
        )
    assert alone == []
    assert [key for _project_key, _version, key in together] == ["freemarker-2.3.34"]
    assert [key for _project_key, _version, key in with_file] == ["freemarker-2.3.34"]


@pytest.mark.asyncio
async def test_one_of_two_sources_deleted_as_a_file_keeps_the_release_current(sessionmaker) -> None:
    # A deleted file follows the same rule as a deleted directory: the release goes when its
    # last source does
    async with sessionmaker() as data:
        await _project(data, "roller", "roller")
        await _release(
            data,
            "roller",
            "6.1.8",
            ("roller/roller-6.1/v6.1.8", "source.tar.gz", _SOURCE),
            ("roller/roller-6.1/v6.1.8", "source.zip", _SOURCE),
        )
        zip_file = ("roller/roller-6.1/v6.1.8", "roller-6.1.8-source.zip")
        tar_file = ("roller/roller-6.1/v6.1.8", "roller-6.1.8-source.tar.gz")
        one = await catalog._resolve_removed_file(data, *zip_file, set(), {zip_file})
        both = await catalog._resolve_removed_file(data, *zip_file, set(), {zip_file, tar_file})
    assert one is None
    assert (both is not None) and (both[2] == "roller-6.1.8")


@pytest.mark.asyncio
async def test_the_last_source_deleted_after_an_earlier_one_retires_the_release(sessionmaker, monkeypatch) -> None:
    # The .zip went in an earlier commit, which left its row as it was, so dist is asked as of
    # this one. A commit with no revision to ask at, or a failed read, keeps the release current
    on_dist = mock.AsyncMock(return_value=False)
    monkeypatch.setattr(catalog.svn, "path_exists", on_dist)
    async with sessionmaker() as data:
        await _project(data, "roller", "roller")
        await _release(
            data,
            "roller",
            "6.1.8",
            ("roller/roller-6.1/v6.1.8", "source.tar.gz", _SOURCE),
            ("roller/roller-6.1/v6.1.8", "source.zip", _SOURCE),
        )
        tar_file = ("roller/roller-6.1/v6.1.8", "roller-6.1.8-source.tar.gz")
        unasked = await catalog._resolve_removed_file(data, *tar_file, set(), {tar_file})
        last = await catalog._resolve_removed_file(data, *tar_file, set(), {tar_file}, 42)
        on_dist.side_effect = RuntimeError("svn unreachable")
        unread = await catalog._resolve_removed_file(data, *tar_file, set(), {tar_file}, 42)
    assert (last is not None) and (last[2] == "roller-6.1.8")
    url, revision = on_dist.await_args.args
    assert url.endswith("/release/roller/roller-6.1/v6.1.8/roller-6.1.8-source.zip")
    assert revision == 42
    assert (unasked, unread) == (None, None)


@pytest.mark.asyncio
async def test_an_already_archived_release_is_left(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "httpd", "httpd")
        await _release(data, "httpd", "2.4.6", ("httpd/2.4.6", "src.tar.gz", _SOURCE), is_archived=True)
        retired = await _removed(data, "httpd/2.4.6")
    assert retired == []


@pytest.mark.asyncio
async def test_a_release_awaiting_announcement_is_flagged_and_left(sessionmaker, monkeypatch) -> None:
    warning = mock.MagicMock()
    monkeypatch.setattr(catalog.log, "warning", warning)
    async with sessionmaker() as data:
        await _project(data, "storm", "storm")
        await _release(
            data, "storm", "3.2.0", ("storm/3.2.0", "src.tar.gz", _SOURCE), phase=sql.ReleasePhase.RELEASE_PREVIEW
        )
        retired = await _removed(data, "storm/3.2.0")
    assert retired == []
    assert "storm-3.2.0" in warning.call_args.args[0]


@pytest.mark.asyncio
async def test_a_directory_no_release_has_files_in_is_warned_about(sessionmaker, monkeypatch) -> None:
    # There's no falling back to guessing a release from the path
    warning = mock.MagicMock()
    monkeypatch.setattr(catalog.log, "warning", warning)
    async with sessionmaker() as data:
        await _project(data, "httpd", "httpd")
        await _release(data, "httpd", "2.4.6", ("httpd/old/2.4.6", "src.tar.gz", _SOURCE))
        retired = await _removed(data, "httpd/2.4.6")
    assert retired == []
    assert "httpd/2.4.6" in warning.call_args.args[0]


@pytest.mark.asyncio
async def test_a_version_directory_moved_in_one_commit_is_not_archived(sessionmaker) -> None:
    # The delete and the add of a move arrive together, and the add names the same release
    async with sessionmaker() as data:
        await _project(data, "asyncband", "asyncband")
        await _release(data, "asyncband", "1.0.0", ("incubator/asyncband/1.0.0", "src.tar.gz", _SOURCE))
        moved = catalog._ReleaseFiles("asyncband", None, "1.0.0")
        moved.files.append(("asyncband/1.0.0", "src.tar.gz", classify.FileType.SOURCE))
        moved.has_source = True
        _releases, _supersessions, archives, _held, _extensions = await catalog._resolve_changes(
            dist_rules.empty(),
            data,
            added={("asyncband", None, "1.0.0"): moved},
            removed_dirs={"incubator/asyncband/1.0.0"},
            removed_files=[],
        )
    assert archives == []


@pytest.mark.asyncio
async def test_a_deleted_version_directory_archives_through_the_resolve_pass(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "httpd", "httpd")
        await _release(data, "httpd", "2.4.6", ("httpd/2.4.6", "src.tar.gz", _SOURCE))
        changes = catalog._structural_changes(dist_rules.empty(), {"release/httpd/2.4.6/": {"flags": "D "}})
        _releases, _supersessions, archives, _held, _extensions = await catalog._resolve_changes(
            dist_rules.empty(), data, changes.added, changes.removed_dirs, changes.removed_files
        )
    assert [(str(project_key), str(version)) for project_key, version in archives] == [("httpd", "2.4.6")]


async def _project(data: db.Session, key: str, committee: str) -> None:
    # A project's default cycle comes from the after_insert hook on Project
    if await data.committee(key=committee).get() is None:
        data.add(sql.Committee(key=committee, name=committee.title(), is_podling=False))
    data.add(sql.Project(key=key, name=f"Apache {key}", committee_key=committee))
    await data.commit()


async def _release(
    data: db.Session,
    project_key: str,
    version: str,
    *files: tuple[str, str, str],
    is_archived: bool = False,
    phase: sql.ReleasePhase = sql.ReleasePhase.RELEASE,
) -> None:
    # Each file is its dist directory, name and classification
    release_key = f"{project_key}-{version}"
    data.add(
        sql.Release(
            key=release_key,
            project_key=project_key,
            cycle_key=f"{project_key}-default",
            version=version,
            phase=phase,
            created=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
            is_archived=is_archived,
        )
    )
    await data.flush()
    for directory, name, classification in files:
        data.add(
            sql.Artifact(
                project_key=project_key,
                version=version,
                artifact_path=f"{project_key}-{version}-{name}",
                release_key=release_key,
                classification=classification,
                download_path_suffix=directory,
            )
        )
    await data.commit()


async def _removed(data: db.Session, directory: str) -> list[str]:
    # The release keys retired by that one directory going
    resolved = await catalog._resolve_removed_directory(data, directory, {directory}, set())
    return [release_key for _project_key, _version, release_key in resolved]
