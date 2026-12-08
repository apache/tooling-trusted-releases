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
from collections.abc import AsyncIterator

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

# A dist path like opendal/reqsign can name two existing projects, opendal-reqsign and the reqsign
# TLP it graduated into, so the watcher has to pick between them rather than take the first (#1907)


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
async def test_a_deleted_directory_archives_the_project_holding_it_not_the_bare_name(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "opendal-reqsign", "opendal")
        await _project(data, "reqsign", "reqsign")
        await _release(data, "opendal-reqsign", "0.20.2", "opendal/reqsign-0.20.2")
        await _release(data, "reqsign", "0.20.9", "reqsign/reqsign-0.20.9")
        changes = catalog._structural_changes(dist_rules.empty(), {"release/opendal/reqsign-0.20.2/": {"flags": "D "}})
        (directory,) = changes.removed_dirs
        resolved = await catalog._resolve_removed_directory(data, directory, changes.removed_dirs, set())
    assert [(str(project), str(version)) for project, version, _key in resolved] == [("opendal-reqsign", "0.20.2")]


@pytest.mark.asyncio
async def test_a_new_release_goes_to_the_project_of_the_dist_committee(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "opendal-reqsign", "opendal")
        await _project(data, "reqsign", "reqsign")
        resolution = await catalog._resolve_release(
            dist_rules.empty(), data, _bundle("opendal", "reqsign", "0.20.10", "opendal/reqsign-0.20.10")
        )
    assert resolution.catalogue is not None
    assert str(resolution.catalogue[0]) == "opendal-reqsign"


@pytest.mark.asyncio
async def test_the_same_version_elsewhere_in_dist_does_not_claim_a_new_release(sessionmaker) -> None:
    # Karaf has its own 4.4.0 under karaf/, which says nothing about camel/karaf 4.4.0
    async with sessionmaker() as data:
        await _project(data, "camel-karaf", "camel")
        await _project(data, "karaf", "karaf")
        await _release(data, "karaf", "4.4.0", "karaf/4.4.0")
        resolution = await catalog._resolve_release(
            dist_rules.empty(), data, _bundle("camel", "karaf", "4.4.0", "camel/karaf/4.4.0")
        )
    assert resolution.catalogue is not None
    assert str(resolution.catalogue[0]) == "camel-karaf"


@pytest.mark.asyncio
async def test_a_project_holding_files_in_another_committees_area_keeps_them(sessionmaker) -> None:
    # Solr's releases from before it left Lucene sit under lucene/solr/ but belong to solr
    async with sessionmaker() as data:
        await _project(data, "lucene-solr", "lucene")
        await _project(data, "solr", "solr")
        await _release(data, "solr", "8.11.4", "lucene/solr/8.11.4")
        resolved = await catalog._resolve_removed_directory(data, "lucene/solr/8.11.4", {"lucene/solr/8.11.4"}, set())
    assert [str(project) for project, _version, _key in resolved] == ["solr"]


@pytest.mark.asyncio
async def test_a_bare_name_in_another_committee_is_not_taken_without_files_in_the_area(sessionmaker) -> None:
    # With no camel-karaf project, camel/karaf is an unknown name and not a release of Karaf
    async with sessionmaker() as data:
        await _project(data, "karaf", "karaf")
        await _release(data, "karaf", "4.4.0", "karaf/4.4.0")
        project = await catalog._resolve_project(dist_rules.empty(), data, "camel", "karaf", "4.5.0")
    assert project is None


@pytest.mark.asyncio
async def test_a_bare_name_in_another_committee_is_taken_where_it_already_publishes(sessionmaker) -> None:
    # Ozone's early releases went out under hadoop/ozone/, so a new one there is Ozone's too
    async with sessionmaker() as data:
        await _project(data, "ozone", "ozone")
        await _release(data, "ozone", "0.5.0", "hadoop/ozone/ozone-0.5.0")
        project = await catalog._resolve_project(dist_rules.empty(), data, "hadoop", "ozone", "0.6.0")
    assert (project is not None) and (project.key == "ozone")


@pytest.mark.asyncio
async def test_a_bare_name_in_a_podlings_area_is_taken_where_it_already_publishes(sessionmaker) -> None:
    # A podling's files sit under incubator/, so that's where another committee's project is
    # looked for
    async with sessionmaker() as data:
        await _project(data, "bar", "bar")
        await _release(data, "bar", "1.0.0", "incubator/foo/bar/1.0.0")
        project = await catalog._resolve_project(dist_rules.empty(), data, "foo", "bar", "1.1.0")
    assert (project is not None) and (project.key == "bar")


@pytest.mark.asyncio
async def test_a_version_catalogued_in_a_podlings_area_decides_between_candidates(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _project(data, "foo-bar", "foo")
        await _project(data, "bar", "bar")
        await _release(data, "bar", "1.0.0", "incubator/foo/bar/1.0.0")
        project = await catalog._resolve_project(dist_rules.empty(), data, "foo", "bar", "1.0.0")
    assert (project is not None) and (project.key == "bar")


def test_a_podlings_directory_under_the_incubator_is_read_as_its_own_area() -> None:
    changes = catalog._structural_changes(
        dist_rules.empty(),
        {
            "release/incubator/casbin/3.12.0-incubating/apache-casbin-incubating-3.12.0-src.tar.gz": {"flags": "A "},
            "release/incubator/casbin/jcasbin-2.0.0-incubating/apache-casbin-jcasbin-2.0.0-incubating-src.zip": {
                "flags": "A "
            },
        },
    )
    assert set(changes.added) == {("casbin", None, "3.12.0-incubating"), ("casbin", "jcasbin", "2.0.0-incubating")}


def test_a_file_directly_under_the_incubator_has_no_podling_area() -> None:
    change = catalog._decompose_change(dist_rules.empty(), "release/incubator/asyncband-1.0.0-incubating-src.tar.gz")
    assert (change is not None) and (change[0] == "incubator")


@pytest.mark.asyncio
async def test_a_second_product_in_a_podlings_area_is_not_filed_on_the_podling(sessionmaker) -> None:
    # Casbin's jcasbin has no project of its own yet, so it's an unknown name and not Casbin (#1949)
    async with sessionmaker() as data:
        await _project(data, "casbin", "casbin")
        await _release(data, "casbin", "3.12.0-incubating", "incubator/casbin/3.12.0-incubating")
        main = await catalog._resolve_project(dist_rules.empty(), data, "casbin", None, "3.13.0-incubating")
        other = await catalog._resolve_project(dist_rules.empty(), data, "casbin", "jcasbin", "2.0.0-incubating")
    assert (main is not None) and (main.key == "casbin")
    assert other is None


def _bundle(committee: str, subproject: str, version: str, directory: str) -> catalog._ReleaseFiles:
    bundle = catalog._ReleaseFiles(committee, subproject, version)
    bundle.files.append((directory, f"apache-{subproject}-{version}-src.tar.gz", classify.FileType.SOURCE))
    bundle.has_source = True
    return bundle


async def _project(data: db.Session, key: str, committee: str) -> None:
    # A project's default cycle comes from the after_insert hook on Project
    if await data.committee(key=committee).get() is None:
        data.add(sql.Committee(key=committee, name=committee.title(), is_podling=False))
    data.add(sql.Project(key=key, name=f"Apache {key}", committee_key=committee))
    await data.commit()


async def _release(data: db.Session, project_key: str, version: str, directory: str) -> None:
    release_key = f"{project_key}-{version}"
    data.add(
        sql.Release(
            key=release_key,
            project_key=project_key,
            cycle_key=f"{project_key}-default",
            version=version,
            phase=sql.ReleasePhase.RELEASE,
            created=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        )
    )
    await data.flush()
    data.add(
        sql.Artifact(
            project_key=project_key,
            version=version,
            artifact_path=f"apache-{project_key}-{version}-src.tar.gz",
            release_key=release_key,
            classification=classify.FileType.SOURCE.value,
            download_path_suffix=directory,
        )
    )
    await data.commit()
