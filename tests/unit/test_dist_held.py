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

import contextlib
import datetime
import unittest.mock as mock
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Final

import pytest
import sqlalchemy.event
import sqlalchemy.ext.asyncio
import sqlalchemy.pool
import sqlmodel

import atr.classify as classify
import atr.db as db
import atr.models.safe as safe
import atr.models.sql as sql
import atr.shared.uncatalogued as uncatalogued
import atr.storage as storage
import atr.storage.writers.dist_held as dist_held
import atr.storage.writers.dist_rule as dist_rule
import atr.svn.catalog as catalog
import atr.svn.dist_rules as dist_rules

# A release the dist watcher can't place in a project is held for a person to file (#1949)

_RELEASED: Final[datetime.datetime] = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)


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
async def test_a_release_with_no_project_is_set_aside_to_hold(sessionmaker) -> None:
    async with sessionmaker() as data:
        data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
        data.add(sql.Project(key="casbin", name="Apache Casbin", committee_key="casbin"))
        await data.commit()
        changes = catalog._structural_changes(
            dist_rules.empty(),
            {
                "release/incubator/casbin/3.12.0-incubating/apache-casbin-3.12.0-incubating-src.tar.gz": {
                    "flags": "A "
                },
                "release/incubator/casbin/jcasbin-2.0.0-incubating/apache-casbin-jcasbin-2.0.0-incubating-src.zip": {
                    "flags": "A "
                },
            },
        )
        releases, _supersessions, _archives, held, _extensions = await catalog._resolve_changes(
            dist_rules.empty(), data, changes.added, set(), []
        )
    assert [str(project_key) for project_key, _version, _artifacts in releases] == ["casbin"]
    assert [(bundle.committee, bundle.subproject, bundle.version) for bundle in held] == [
        ("casbin", "jcasbin", "2.0.0-incubating")
    ]


@pytest.mark.asyncio
async def test_a_held_release_gains_files_survives_a_move_and_is_archived_when_its_last_source_goes(
    sessionmaker, monkeypatch
) -> None:
    source = "apache-casbin-jcasbin-2.0.0-src.zip"
    old, new = "release/incubator/casbin/jcasbin-2.0.0", "release/casbin/jcasbin-2.0.0"
    on_dist = mock.AsyncMock(return_value=True)
    left_dist = await _watching(sessionmaker, monkeypatch, on_dist, write=True)
    async with sessionmaker() as data:
        data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
        data.add(sql.Project(key="casbin", name="Apache Casbin", committee_key="casbin"))
        await data.commit()

    async def row() -> sql.DistHeldRelease:
        async with sessionmaker() as data:
            (held,) = await data.dist_held_release().all()
        return held

    # Published with no project to take it, then its binary a commit later
    await catalog.catalogue_commit(_commit(101, {f"{old}/{source}": "A "}))
    await catalog.catalogue_commit(_commit(102, {f"{old}/apache-casbin-jcasbin-2.0.0-bin.zip": "A "}))
    published = await row()
    # Moved out of the Incubator in one commit, where it's found on dist at its new path
    await catalog.catalogue_commit(_commit(103, {f"{old}/": "D ", f"{new}/{source}": "A "}))
    moved = await row()
    left_dist.assert_not_awaited()
    # Then its source is deleted, and the one under the Incubator went with the move
    on_dist.return_value = False
    await catalog.catalogue_commit(_commit(104, {f"{new}/{source}": "D "}))
    gone = await row()
    assert (published.committee_key, len(published.files), published.archived) == ("casbin", 2, None)
    assert (len(moved.files), moved.archived) == (3, None)
    assert gone.archived == datetime.datetime(2026, 12, 1, 10, 0, 4, tzinfo=datetime.UTC)
    assert on_dist.await_args.args[1] == 104


@pytest.mark.asyncio
async def test_report_mode_holds_nothing(sessionmaker, monkeypatch) -> None:
    await _watching(sessionmaker, monkeypatch, mock.AsyncMock(return_value=True), write=False)
    path = "release/incubator/casbin/jcasbin-2.0.0/apache-casbin-jcasbin-2.0.0-src.zip"
    await catalog.catalogue_commit(_commit(101, {path: "A "}))
    async with sessionmaker() as data:
        rows = await data.dist_held_release().all()
    assert not rows


@pytest.mark.asyncio
async def test_holding_hands_the_writer_the_release_as_the_commit_wrote_it() -> None:
    bundle = catalog._ReleaseFiles("casbin", "jcasbin", "2.0.0-incubating")
    bundle.files.append(("incubator/casbin/jcasbin-2.0.0-incubating", "jcasbin-src.zip", classify.FileType.SOURCE))
    wadcs = mock.MagicMock()
    wadcs.dist_held_hold = mock.AsyncMock()
    await catalog._hold(wadcs, [bundle], _RELEASED, 101, "alice")
    wadcs.dist_held_hold.assert_awaited_once_with(
        "casbin",
        "jcasbin",
        "2.0.0-incubating",
        ["incubator/casbin/jcasbin-2.0.0-incubating/jcasbin-src.zip"],
        _RELEASED,
        101,
        "alice",
    )


@pytest.mark.asyncio
async def test_a_held_release_is_one_row_that_later_files_join(sessionmaker) -> None:
    async with sessionmaker() as data:
        writer = _writer(data)
        first = await writer.hold("casbin", "jcasbin", "2.0.0-RC1", ["a/src.zip"], _RELEASED)
        again = await writer.hold("casbin", "jcasbin", "2.0.0-rc1", ["a/bin.zip", "a/src.zip"], _RELEASED)
        other = await writer.hold("casbin", "jcasbin", "2.1.0", ["b/src.zip"], _RELEASED)
        rows = await data.dist_held_release(area="casbin").all()
    assert again.id == first.id
    assert again.files == ["a/bin.zip", "a/src.zip"]
    assert again.version == "2.0.0-RC1"
    assert other.id != first.id
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_a_held_release_goes_to_the_areas_committee_where_there_is_one(sessionmaker) -> None:
    async with sessionmaker() as data:
        data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
        await data.commit()
        writer = _writer(data)
        known = await writer.hold("casbin", "jcasbin", "2.0.0", ["a/src.zip"], _RELEASED)
        unknown = await writer.hold("nosuchpmc", None, "1.0.0", ["b/src.zip"], _RELEASED)
    assert (known.area, known.committee_key) == ("casbin", "casbin")
    assert (unknown.area, unknown.committee_key) == ("nosuchpmc", None)


@pytest.mark.asyncio
async def test_a_committee_disowning_a_name_hands_its_waiting_releases_to_the_admins(sessionmaker) -> None:
    async with sessionmaker() as data:
        data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
        data.add(sql.Committee(key="hadoop", name="Hadoop", is_podling=False))
        await data.commit()
        writer = _writer(data)
        await writer.hold("casbin", "jcasbin", "2.0.0", ["a/src.zip"], _RELEASED)
        await writer.hold("casbin", "jcasbin", "2.1.0", ["b/src.zip"], _RELEASED)
        await writer.hold("casbin", "govaluate", "1.0.0", ["c/src.zip"], _RELEASED)
        not_theirs = await _member(data, "hadoop").disown("casbin", "jcasbin")
        theirs = await _member(data, "casbin").disown("casbin", "jcasbin")
        rows = await data.dist_held_release(area="casbin").all()
    assert (not_theirs, theirs) == (0, 2)
    assert {(row.subproject, row.committee_key) for row in rows} == {("jcasbin", None), ("govaluate", "casbin")}


@pytest.mark.asyncio
async def test_a_member_files_only_their_own_waiting_releases_under_their_own_projects(
    sessionmaker, monkeypatch
) -> None:
    async with sessionmaker() as data:
        admin = _admin(data)
        monkeypatch.setattr(dist_held.storage, "WriteAsFoundationAdmin", mock.MagicMock(return_value=admin))
        data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
        data.add(sql.Committee(key="hadoop", name="Hadoop", is_podling=False))
        data.add(sql.Project(key="casbin", name="Apache Casbin", committee_key="casbin"))
        data.add(sql.Project(key="hadoop", name="Apache Hadoop", committee_key="hadoop"))
        await data.commit()
        row = await _writer(data).hold("casbin", "jcasbin", "2.0.0", ["a/src.zip"], _RELEASED)
        if row.id is None:
            raise AssertionError("the held row has no id")
        casbin, hadoop = _member(data, "casbin"), _member(data, "hadoop")
        # Refused for another committee's project or another committee's row, by either method
        with pytest.raises(storage.AccessError, match="not one of casbin's"):
            await casbin.add_remap("casbin", "jcasbin", safe.ProjectKey("hadoop"), ["2.0.0"])
        with pytest.raises(storage.AccessError, match="nothing waiting"):
            await hadoop.add_remap("casbin", "jcasbin", safe.ProjectKey("hadoop"), ["2.0.0"])
        with pytest.raises(storage.AccessError, match="not waiting on this committee"):
            await hadoop.catalogue(row.id, safe.ProjectKey("hadoop"), safe.VersionKey("2.0.0"), [])
        with pytest.raises(storage.AccessError, match="not one of casbin's"):
            await casbin.catalogue(row.id, safe.ProjectKey("hadoop"), safe.VersionKey("2.0.0"), [])
        admin.dist_rule.add.assert_not_awaited()
        admin.release.catalogue_release.assert_not_awaited()
        before = datetime.datetime.now(datetime.UTC).date().isoformat()
        await casbin.add_remap("casbin", "jcasbin", safe.ProjectKey("casbin"), ["2.0.0", "2.1.0"])
        after = datetime.datetime.now(datetime.UTC).date().isoformat()
        failure = await casbin.catalogue(row.id, safe.ProjectKey("casbin"), safe.VersionKey("2.0.0"), [])
        rows = await data.dist_held_release().all()
    assert failure is None
    rule = admin.dist_rule.add.await_args.kwargs
    assert (rule["committee"], rule["subproject"], rule["target"]) == ("casbin", "jcasbin", "casbin")
    assert rule["note"] in {f"Uncatalogued releases 2.0.0, 2.1.0 filed by system on {day}" for day in (before, after)}
    admin.release.catalogue_release.assert_awaited_once()
    admin.checks.dist_queue.assert_awaited_once_with(safe.ProjectKey("casbin"), safe.VersionKey("2.0.0"))
    assert not rows


@pytest.mark.asyncio
async def test_a_release_that_left_dist_while_waiting_is_filed_as_archived(sessionmaker) -> None:
    gone = datetime.datetime(2026, 12, 5, tzinfo=datetime.UTC)
    project, version = safe.ProjectKey("casbin"), safe.VersionKey("2.0.0")
    async with sessionmaker() as data:
        admin = _admin(data)
        row = await admin.dist_held.hold("casbin", "jcasbin", "2.0.0", ["a/src.zip"], _RELEASED)
        current = await admin.dist_held.hold("casbin", "jcasbin", "2.1.0", ["b/src.zip"], _RELEASED)
        if (row.id is None) or (current.id is None):
            raise AssertionError("a held row has no id")
        await admin.dist_held.left_dist(row.id, gone)
        admin.release.archive.return_value = "Release casbin 2.0.0 not found"
        unarchived = await admin.dist_held.catalogue(row.id, project, version, [])
        waiting = len(await data.dist_held_release().all())
        admin.release.archive.return_value = None
        filed = await admin.dist_held.catalogue(row.id, project, version, [])
        await admin.dist_held.catalogue(current.id, project, safe.VersionKey("2.1.0"), [])
        rows = await data.dist_held_release().all()
    # A failed archive leaves the row waiting, and only the release that left dist is archived
    assert (unarchived, waiting) == ("Release casbin 2.0.0 not found", 2)
    assert filed is None
    assert admin.release.archive.await_args_list == [mock.call(project, version, gone)] * 2
    # Only the release still on dist has files there to check
    assert admin.checks.dist_queue.await_args_list == [mock.call(project, safe.VersionKey("2.1.0"))]
    assert not rows


@pytest.mark.asyncio
async def test_filing_again_finishes_a_release_the_project_already_has(sessionmaker, monkeypatch) -> None:
    # The earlier filing catalogued 2.0.0 and then failed, which left its row. 2.1.0 the project
    # has as some other release
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    gone = datetime.datetime(2026, 12, 5, tzinfo=datetime.UTC)
    async with sessionmaker() as data:
        data.add(sql.ProjectCycle(cycle_key="casbin-2", cycle="2", project_key="casbin", lts=False))
        await data.flush()
        for version, name in (("2.0.0", "j-2.0.0-src.zip"), ("2.1.0", "other-2.1.0-src.zip")):
            data.add(
                sql.Release(
                    key=f"casbin-{version}",
                    project_key="casbin",
                    cycle_key="casbin-2",
                    version=version,
                    phase=sql.ReleasePhase.RELEASE,
                    created=_RELEASED,
                )
            )
            await data.flush()
            data.add(
                sql.Artifact(
                    project_key="casbin",
                    version=version,
                    artifact_path=name,
                    release_key=f"casbin-{version}",
                    classification=classify.FileType.SOURCE.value,
                    download_path_suffix=f"incubator/casbin/jcasbin-{version}",
                    svn_revision=101,
                )
            )
        await data.commit()
        (first,) = await data.dist_held_release(version="2.0.0").all()
        if first.id is None:
            raise AssertionError("the held row has no id")
        first.commits = {path: {"revision": 101} for path in first.files}
        await data.commit()
    await wafa.dist_held.left_dist(first.id, gone)
    refused = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)
    async with sessionmaker() as data:
        (other,) = await data.dist_held_release(version="2.1.0").all()
        await data.delete(other)
        await data.commit()
    finished = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)
    async with sessionmaker() as data:
        rows = await data.dist_held_release().all()
    assert refused == (False, "Project casbin already has 2.1.0, so nothing was filed.", False)
    assert finished == (True, "Filed 1 release of casbin/jcasbin under casbin.", False)
    # Catalogued already, so only the archiving it never got and its row are left to do
    wafa.release.catalogue_release.assert_not_awaited()
    wafa.dist_rule.add.assert_not_awaited()
    wafa.release.archive.assert_awaited_once_with(safe.ProjectKey("casbin"), safe.VersionKey("2.0.0"), gone)
    # It has left dist, so there's nothing there to check
    wafa.checks.dist_queue.assert_not_awaited()
    assert not rows


@pytest.mark.asyncio
async def test_filing_again_queues_the_check_a_failed_filing_missed(sessionmaker, monkeypatch) -> None:
    # The earlier filing catalogued 2.0.0 and failed before its check was queued
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    async with sessionmaker() as data:
        data.add(sql.ProjectCycle(cycle_key="casbin-2", cycle="2", project_key="casbin", lts=False))
        await data.flush()
        data.add(
            sql.Release(
                key="casbin-2.0.0",
                project_key="casbin",
                cycle_key="casbin-2",
                version="2.0.0",
                phase=sql.ReleasePhase.RELEASE,
                created=_RELEASED,
            )
        )
        await data.flush()
        data.add(
            sql.Artifact(
                project_key="casbin",
                version="2.0.0",
                artifact_path="j-2.0.0-src.zip",
                release_key="casbin-2.0.0",
                classification=classify.FileType.SOURCE.value,
                download_path_suffix="incubator/casbin/jcasbin-2.0.0",
            )
        )
        (other,) = await data.dist_held_release(version="2.1.0").all()
        await data.delete(other)
        await data.commit()

    finished = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)

    assert finished == (True, "Filed 1 release of casbin/jcasbin under casbin.", False)
    wafa.release.catalogue_release.assert_not_awaited()
    wafa.checks.dist_queue.assert_awaited_once_with(safe.ProjectKey("casbin"), safe.VersionKey("2.0.0"))


@pytest.mark.asyncio
async def test_filing_as_a_member_takes_only_the_releases_waiting_on_their_committee(sessionmaker, monkeypatch) -> None:
    await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    wacm = mock.MagicMock()
    wacm.committee_key = "hadoop"
    wacm.dist_held.catalogue = mock.AsyncMock(return_value=None)
    outcome = await uncatalogued.file(uncatalogued.MemberFiler(wacm), "casbin", "jcasbin", "casbin", None)
    assert not outcome.done
    wacm.dist_held.catalogue.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_later_release_of_a_disowned_name_waits_on_the_admins(sessionmaker) -> None:
    async with sessionmaker() as data:
        data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
        await data.commit()
        writer = _writer(data)
        await writer.hold("casbin", "jcasbin", "2.0.0", ["a/src.zip"], _RELEASED)
        await _member(data, "casbin").disown("casbin", "jcasbin")
        later = await writer.hold("casbin", "jcasbin", "2.1.0", ["b/src.zip"], _RELEASED)
        other = await writer.hold("casbin", "govaluate", "1.0.0", ["c/src.zip"], _RELEASED)
    assert later.committee_key is None
    assert other.committee_key == "casbin"


@pytest.mark.asyncio
async def test_a_waiting_release_whose_last_source_leaves_dist_keeps_waiting_as_archived(
    sessionmaker, monkeypatch
) -> None:
    monkeypatch.setattr(catalog.svn, "path_exists", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(catalog.db, "session", sessionmaker)
    gone = datetime.datetime(2026, 12, 5, tzinfo=datetime.UTC)
    held = {
        # Its only source, deleted alone, leaving a signature
        "2.0.0": ["casbin/j-2.0.0/j-2.0.0-src.zip", "casbin/j-2.0.0/j-2.0.0-src.zip.asc"],
        # Its binary deleted, which leaves the source
        "2.1.0": ["casbin/j-2.1.0/j-2.1.0-src.zip", "casbin/j-2.1.0/j-2.1.0-bin.zip"],
        # Its source deleted, which leaves only a binary
        "2.2.0": ["casbin/j-2.2.0/j-2.2.0-src.zip", "casbin/j-2.2.0/j-2.2.0-bin.zip"],
        # Its directory deleted
        "2.3.0": ["casbin/j-2.3.0/j-2.3.0-src.zip"],
    }
    removed = [
        ("casbin/j-2.0.0", "j-2.0.0-src.zip"),
        ("casbin/j-2.1.0", "j-2.1.0-bin.zip"),
        ("casbin/j-2.2.0", "j-2.2.0-src.zip"),
    ]
    async with sessionmaker() as data:
        writer = _writer(data)
        wadcs = mock.MagicMock()
        wadcs.dist_held_left_dist = writer.left_dist
        for version, files in held.items():
            await writer.hold("casbin", "jcasbin", version, files, _RELEASED)
        await catalog._archive_held(wadcs, {"casbin/j-2.3.0"}, removed, gone, 7)
        archived = {row.version: row.archived for row in await data.dist_held_release().all()}
        files_kept = {row.version: row.files for row in await data.dist_held_release().all()}
        # Published again, it's back on dist
        back = await writer.hold("casbin", "jcasbin", "2.0.0", ["casbin/j-2.0.0/j-2.0.0-src.zip"], _RELEASED)
    assert archived == {"2.0.0": gone, "2.1.0": None, "2.2.0": gone, "2.3.0": gone}
    # The row keeps every file it had, as a catalogued release keeps its artifact rows
    assert files_kept == {version: sorted(files) for version, files in held.items()}
    assert back.archived is None


@pytest.mark.asyncio
async def test_a_waiting_release_whose_other_source_went_earlier_is_archived_by_asking_dist(
    sessionmaker, monkeypatch
) -> None:
    on_dist = mock.AsyncMock(return_value=True)
    monkeypatch.setattr(catalog.svn, "path_exists", on_dist)
    monkeypatch.setattr(catalog.db, "session", sessionmaker)
    files = ["casbin/j-2.0.0/j-2.0.0-src.zip", "casbin/j-2.0.0/j-2.0.0-src.tar.gz"]
    removed = [("casbin/j-2.0.0", "j-2.0.0-src.zip")]
    async with sessionmaker() as data:
        writer = _writer(data)
        wadcs = mock.MagicMock()
        wadcs.dist_held_left_dist = writer.left_dist
        await writer.hold("casbin", "jcasbin", "2.0.0", files, _RELEASED)
        await catalog._archive_held(wadcs, set(), removed, _RELEASED, 7)
        (there,) = await data.dist_held_release().all()
        still_there = there.archived
        # With no revision to ask at, the other source is taken as still there
        on_dist.return_value = False
        await catalog._archive_held(wadcs, set(), removed, _RELEASED, None)
        (unasked,) = await data.dist_held_release().all()
        without_revision = unasked.archived
        await catalog._archive_held(wadcs, set(), removed, _RELEASED, 7)
        (gone,) = await data.dist_held_release().all()
    assert (still_there, without_revision, gone.archived) == (None, None, _RELEASED)
    url, revision = on_dist.await_args.args
    assert url.endswith("/release/casbin/j-2.0.0/j-2.0.0-src.tar.gz")
    assert revision == 7


@pytest.mark.asyncio
async def test_a_whole_area_going_leaves_its_waiting_releases_as_they_are(sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(catalog.svn, "path_exists", mock.AsyncMock(return_value=False))
    monkeypatch.setattr(catalog.db, "session", sessionmaker)
    async with sessionmaker() as data:
        writer = _writer(data)
        wadcs = mock.MagicMock()
        wadcs.dist_held_left_dist = writer.left_dist
        await writer.hold("casbin", "jcasbin", "2.0.0", ["incubator/casbin/j-2.0.0/j-2.0.0-src.zip"], _RELEASED)
        await catalog._archive_held(wadcs, {"incubator/casbin", "incubator"}, [], _RELEASED, 7)
        (row,) = await data.dist_held_release().all()
    assert row.archived is None


@pytest.mark.asyncio
async def test_files_published_later_with_no_source_join_a_waiting_release_only(sessionmaker) -> None:
    async with sessionmaker() as data:
        writer = _writer(data)
        await writer.hold("casbin", "jcasbin", "2.0.0", ["d/j-2.0.0/src.zip"], _RELEASED)
        joined = await writer.join("casbin", "jcasbin", "2.0.0", ["d/j-2.0.0/bin.zip"])
        unknown = await writer.join("casbin", "jcasbin", "9.9.9", ["d/j-9.9.9/bin.zip"])
        rows = await data.dist_held_release().all()
    assert (joined, unknown) == (True, False)
    assert [row.files for row in rows] == [["d/j-2.0.0/bin.zip", "d/j-2.0.0/src.zip"]]


def test_the_watcher_keeps_every_deleted_directory_and_the_files_added_with_no_source() -> None:
    changes = catalog._structural_changes(
        dist_rules.empty(),
        {
            "release/incubator/iotdb/": {"flags": "D "},
            "release/casbin/jcasbin-2.0.0/apache-casbin-jcasbin-2.0.0-bin.zip": {"flags": "A "},
        },
    )
    # A podling's whole area going is no archival. It's kept as a deleted directory all the same,
    # and _archive_held leaves whole areas out
    assert not changes.removed_dirs
    assert changes.deleted_dirs == {"incubator/iotdb"}
    assert not changes.added
    assert [(b.committee, b.subproject, b.version) for b in changes.without_source] == [("casbin", "jcasbin", "2.0.0")]


@pytest.mark.asyncio
async def test_a_main_product_release_is_held_apart_from_a_named_one(sessionmaker) -> None:
    async with sessionmaker() as data:
        writer = _writer(data)
        main = await writer.hold("newpodling", None, "1.0.0", ["a/src.zip"], _RELEASED)
        named = await writer.hold("newpodling", "tools", "1.0.0", ["b/src.zip"], _RELEASED)
        main_again = await writer.hold("newpodling", None, "1.0.0", ["a/src.zip.asc"], _RELEASED)
    assert main.id != named.id
    assert main_again.id == main.id


@pytest.mark.asyncio
async def test_a_waiting_release_the_watcher_goes_on_to_catalogue_leaves_the_table(sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(catalog.db, "session", sessionmaker)
    async with sessionmaker() as data:
        data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
        data.add(sql.Project(key="casbin-jcasbin", name="Apache Casbin jCasbin", committee_key="casbin"))
        data.add(sql.ProjectCycle(cycle_key="casbin-jcasbin-2", cycle="2", project_key="casbin-jcasbin", lts=False))
        await data.commit()
        writer = _writer(data)
        await writer.hold("casbin", "jcasbin", "2.0.0-RC1", ["a/src.zip"], _RELEASED)
        await writer.hold("casbin", "jcasbin", "2.1.0", ["b/src.zip"], _RELEASED)
        await writer.hold("casbin", "jcasbin", "2.2.0", ["c/src.zip"], _RELEASED)
        for version in ("2.0.0-rc1", "2.2.0"):
            data.add(
                sql.Release(
                    key=f"casbin-jcasbin-{version}",
                    project_key="casbin-jcasbin",
                    cycle_key="casbin-jcasbin-2",
                    version=version,
                    phase=sql.ReleasePhase.RELEASE,
                    created=_RELEASED,
                )
            )
        data.add(
            sql.Artifact(
                project_key="casbin-jcasbin",
                version="2.0.0-rc1",
                artifact_path="src.zip",
                release_key="casbin-jcasbin-2.0.0-rc1",
                download_path_suffix="a",
            )
        )
        await data.commit()
        wadcs = mock.MagicMock()
        wadcs.dist_held_catalogued = writer.catalogued
        # The commit published 2.0.0-rc1 and 2.1.0 again. Only the first is catalogued, and 2.2.0
        # is catalogued but wasn't in the commit
        added = {
            ("casbin", "jcasbin", "2.0.0-rc1"): catalog._ReleaseFiles("casbin", "jcasbin", "2.0.0-rc1"),
            ("casbin", "jcasbin", "2.1.0"): catalog._ReleaseFiles("casbin", "jcasbin", "2.1.0"),
        }
        await catalog._drop_catalogued_held(wadcs, dist_rules.empty(), added)
        left = sorted(row.version for row in await data.dist_held_release().all())
    assert left == ["2.1.0", "2.2.0"]


@pytest.mark.asyncio
async def test_files_with_no_source_are_kept_only_where_a_release_waits_for_them(sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(catalog.db, "session", sessionmaker)
    monkeypatch.setattr(
        catalog.svn, "list_files", mock.AsyncMock(return_value=["apache-casbin-jcasbin-2.0.0-rc1-bin.zip"])
    )
    async with sessionmaker() as data:
        await _writer(data).hold("casbin", "jcasbin", "2.0.0-RC1", ["a/src.zip"], _RELEASED)
    changes = catalog._structural_changes(
        dist_rules.empty(),
        {
            # Binaries published by copying a directory, whose files the commit doesn't name
            "release/casbin/jcasbin-2.0.0-rc1/": {"flags": "A "},
            "release/casbin/jcasbin-9.9.9/apache-casbin-jcasbin-9.9.9-bin.zip": {"flags": "A "},
        },
    )
    copied = await catalog._expand_copied(dist_rules.empty(), changes.copied, changes.added)
    joinable = await catalog._joinable(changes.without_source + copied)
    assert not changes.added
    assert len(changes.without_source) == 1
    assert [(b.committee, b.subproject, b.version.lower()) for b in joinable] == [("casbin", "jcasbin", "2.0.0-rc1")]
    assert await catalog._joinable([]) == []


@pytest.mark.asyncio
async def test_a_catalogued_release_leaves_the_table(sessionmaker) -> None:
    async with sessionmaker() as data:
        data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
        data.add(sql.Project(key="casbin-jcasbin", name="Apache Casbin jCasbin", committee_key="casbin"))
        await data.commit()
        writer = _writer(data)
        row = await writer.hold("casbin", "jcasbin", "2.0.0", ["a/src.zip"], _RELEASED)
        if row.id is None:
            raise AssertionError("the held row has no id")
        await writer.catalogued(row.id, "casbin-jcasbin")
        with pytest.raises(storage.AccessError, match="not found"):
            await writer.catalogued(row.id, "casbin-jcasbin")
        rows = await data.dist_held_release().all()
    assert not rows


def test_a_held_release_rebuilds_into_the_artifacts_a_commit_would_give() -> None:
    directory = "incubator/casbin/jcasbin-2.0.0-incubating"
    name = "apache-casbin-jcasbin-2.0.0-incubating-src.tar.gz"
    files = [f"{directory}/{name}", f"{directory}/{name}.asc", f"{directory}/{name}.sha512"]
    (artifact,) = catalog.held_artifacts("casbin", "jcasbin", "2.0.0-incubating", files, {})
    assert (artifact.artifact_path, artifact.download_path_suffix) == (name, directory)
    assert artifact.classification == classify.FileType.SOURCE.value
    assert (artifact.signature_path, artifact.checksum_path) == (f"{name}.asc", f"{name}.sha512")
    assert (artifact.svn_revision, artifact.svn_committer) == (None, None)


@pytest.mark.asyncio
async def test_a_held_release_keeps_the_commit_of_each_file_for_filing_later(sessionmaker) -> None:
    directory = "incubator/casbin/jcasbin-2.0.0"
    source, binary = f"{directory}/jcasbin-2.0.0-src.zip", f"{directory}/jcasbin-2.0.0-bin.zip"
    async with sessionmaker() as data:
        writer = _writer(data)
        await writer.hold("casbin", "jcasbin", "2.0.0", [source], _RELEASED, 101, "alice")
        await writer.join("casbin", "jcasbin", "2.0.0", [binary], 102, "bob")
        # The source published again in a later commit is put down to that one
        row = await writer.hold("casbin", "jcasbin", "2.0.0", [source], _RELEASED, 103, "carol")
    artifacts = catalog.held_artifacts(row.area, row.subproject, row.version, row.files, row.commits)
    assert sorted((a.artifact_path, a.svn_revision, a.svn_committer) for a in artifacts) == [
        ("jcasbin-2.0.0-bin.zip", 102, "bob"),
        ("jcasbin-2.0.0-src.zip", 103, "carol"),
    ]


@pytest.mark.asyncio
async def test_filing_under_a_new_project_creates_it_and_catalogues_each_release(sessionmaker, monkeypatch) -> None:
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", None, "Apache Casbin jCasbin")
    async with sessionmaker() as data:
        rows = await data.dist_held_release().all()
    assert outcome == (True, "Filed 2 releases of casbin/jcasbin under casbin-jcasbin.", False)
    wafa.project.create.assert_awaited_once()
    # casbin/jcasbin already reaches casbin-jcasbin by name, so no rule is needed
    wafa.dist_rule.add.assert_not_awaited()
    assert [str(call.args[0]) for call in wafa.release.catalogue_release.await_args_list] == ["casbin-jcasbin"] * 2
    wafa.release.archive.assert_not_awaited()
    assert not rows


@pytest.mark.asyncio
async def test_filing_under_a_project_that_has_one_of_the_versions_files_nothing(sessionmaker, monkeypatch) -> None:
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    async with sessionmaker() as data:
        data.add(
            sql.Release(
                key="casbin-2.1.0",
                project_key="casbin",
                cycle_key="casbin-default",
                version="2.1.0",
                phase=sql.ReleasePhase.RELEASE,
                created=_RELEASED,
            )
        )
        await data.commit()
    as_admin = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)
    wacm = mock.MagicMock()
    wacm.committee_key = "casbin"
    as_member = await uncatalogued.file(uncatalogued.MemberFiler(wacm), "casbin", "jcasbin", "casbin", None)
    assert as_admin == (False, "Project casbin already has 2.1.0, so nothing was filed.", False)
    assert as_member == (False, as_admin.message, True)
    wafa.dist_rule.add.assert_not_awaited()
    wafa.release.catalogue_release.assert_not_awaited()


@pytest.mark.asyncio
async def test_filing_under_a_project_with_the_version_in_another_case_files_nothing(sessionmaker, monkeypatch) -> None:
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    async with sessionmaker() as data:
        await _writer(data).hold("casbin", "jcasbin", "3.0.0-m1", ["d/j-3.0.0-m1/j-3.0.0-m1-src.zip"], _RELEASED)
        data.add(
            sql.Release(
                key="casbin-3.0.0-M1",
                project_key="casbin",
                cycle_key="casbin-default",
                version="3.0.0-M1",
                phase=sql.ReleasePhase.RELEASE,
                created=_RELEASED,
            )
        )
        await data.commit()
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)
    assert outcome == (False, "Project casbin already has 3.0.0-m1, so nothing was filed.", False)
    wafa.dist_rule.add.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_new_project_takes_its_name_through_the_project_name_rules(sessionmaker, monkeypatch) -> None:
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    bad = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", None, "  ")
    assert not bad.done
    wafa.project.create.assert_not_awaited()
    good = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", None, "Casbin Java")
    assert good.done
    assert wafa.project.create.await_args.args[1] == "Apache Casbin Java"


@pytest.mark.asyncio
async def test_filing_writes_nothing_when_no_release_has_a_valid_version(sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(uncatalogued.db, "session", sessionmaker)
    async with sessionmaker() as data:
        data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
        await data.commit()
        await _writer(data).hold("casbin", "jcasbin", "not a version", ["d/j/j-src.zip"], _RELEASED)
    wafa = mock.MagicMock()
    wafa.project.create = mock.AsyncMock()
    wafa.dist_rule.add = mock.AsyncMock()
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", None, "Casbin Java")
    assert not outcome.done
    wafa.project.create.assert_not_awaited()
    wafa.dist_rule.add.assert_not_awaited()


@pytest.mark.asyncio
async def test_filing_under_a_project_the_name_does_not_reach_writes_a_remap(sessionmaker, monkeypatch) -> None:
    # jcasbin filed under the main project: the watcher wouldn't send casbin/jcasbin to casbin by
    # name, so a remap is written
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)
    assert outcome.done
    wafa.project.create.assert_not_awaited()
    wafa.dist_rule.add.assert_awaited_once()
    rule = wafa.dist_rule.add.await_args.kwargs
    assert (rule["kind"], rule["committee"], rule["subproject"], rule["pattern"], rule["target"]) == (
        sql.DistRuleKind.PROJECT_REMAP,
        "casbin",
        "jcasbin",
        None,
        "casbin",
    )


@pytest.mark.asyncio
async def test_filing_under_a_missing_project_is_refused_when_not_asked_to_make_it(sessionmaker, monkeypatch) -> None:
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin-jcasbin", None)
    assert not outcome.done
    wafa.release.catalogue_release.assert_not_awaited()


@pytest.mark.asyncio
async def test_filing_against_a_rule_that_points_elsewhere_is_refused(sessionmaker, monkeypatch) -> None:
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin", "casbin-other"], remap="casbin-other")
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)
    assert not outcome.done
    assert "casbin-other" in outcome.message
    wafa.release.catalogue_release.assert_not_awaited()


@pytest.mark.asyncio
async def test_filing_is_refused_where_its_remap_would_change_how_another_path_is_read(
    sessionmaker, monkeypatch
) -> None:
    # A remap of jcasbin also claims a jcasbin directory nested under another name, so tools 1.0
    # would be read as a jcasbin release. Nothing is written
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    async with sessionmaker() as data:
        data.add(
            sql.Artifact(
                project_key="casbin",
                version="1.0",
                artifact_path="casbin-tools-1.0-src.zip",
                download_path_suffix="incubator/casbin/tools/jcasbin",
            )
        )
        await data.commit()
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)
    assert not outcome.done
    assert "incubator/casbin/tools/jcasbin/casbin-tools-1.0-src.zip" in outcome.message
    wafa.project.create.assert_not_awaited()
    wafa.dist_rule.add.assert_not_awaited()
    wafa.release.catalogue_release.assert_not_awaited()


@pytest.mark.asyncio
async def test_filing_ignores_a_disabled_remap_of_the_name(sessionmaker, monkeypatch) -> None:
    # A disabled remap to casbin doesn't stop jcasbin being filed under a new project of its own
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    async with sessionmaker() as data:
        data.add(
            sql.DistRule(
                kind=sql.DistRuleKind.PROJECT_REMAP,
                committee="casbin",
                subproject="jcasbin",
                target="casbin",
                enabled=False,
            )
        )
        await data.commit()
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", None, "Casbin Java")
    assert outcome.done, outcome.message
    wafa.project.create.assert_awaited_once()
    assert wafa.release.catalogue_release.await_count == 2


@pytest.mark.asyncio
async def test_filing_is_not_refused_for_a_path_already_filed_under_the_project(sessionmaker, monkeypatch) -> None:
    # jcasbin 1.0 was filed under casbin by hand. The remap changes only which project its reading
    # names, and that is the project it is already under
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    async with sessionmaker() as data:
        data.add(
            sql.Artifact(
                project_key="casbin",
                version="1.0.0",
                artifact_path="j-1.0.0-src.zip",
                download_path_suffix="incubator/casbin/jcasbin-1.0.0",
            )
        )
        await data.commit()
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)
    assert outcome.done, outcome.message
    wafa.dist_rule.add.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_name_has_one_enabled_remap_and_a_disabled_one_is_checked_on_enabling(sessionmaker) -> None:
    async with sessionmaker() as data:
        disabled = sql.DistRule(
            kind=sql.DistRuleKind.PROJECT_REMAP,
            committee="casbin",
            subproject="jcasbin",
            target="casbin",
            enabled=False,
        )
        data.add(disabled)
        await data.commit()
        await data.refresh(disabled)
        write = mock.MagicMock()
        write.authorisation.asf_uid = "system"
        writer = dist_rule.FoundationAdmin(write, mock.MagicMock(), data)
        # The disabled remap is ignored, so a new one of the name can be added
        added = await writer.add(sql.DistRuleKind.PROJECT_REMAP, "casbin", "jcasbin", None, "casbin-jcasbin", None)
        disabled_id, added_id = disabled.id, added.id
        assert (disabled_id is not None) and (added_id is not None)
        with pytest.raises(storage.AccessError, match="already remaps"):
            await writer.add(sql.DistRuleKind.PROJECT_REMAP, "casbin", "jcasbin", None, "casbin", None)
        # The disabled one can't be enabled while the new one is in force
        with pytest.raises(storage.AccessError, match=f"Dist rule {added_id} already remaps"):
            await writer.set_enabled(disabled_id, True)
        await writer.set_enabled(added_id, False)
        await writer.set_enabled(disabled_id, True)
        # Another name in the area is free to have its own
        await writer.add(sql.DistRuleKind.PROJECT_REMAP, "casbin", "pycasbin", None, "casbin", None)
        rules = await data.dist_rule(enabled=True).all()
    assert sorted((rule.subproject, rule.target) for rule in rules) == [("jcasbin", "casbin"), ("pycasbin", "casbin")]


def test_a_remap_of_a_module_component_changes_how_its_modules_are_read() -> None:
    # The watcher collapses sling modules to their component before it looks for a remap, so the
    # rule changes shown before one is added must do the same
    path = "release/sling/org.apache.sling.auth.core-1.6.4-source-release.zip"
    after = dist_rules.snapshot(
        [dist_rules.Row(str(sql.DistRuleKind.PROJECT_REMAP), "sling", "auth", None, "sling-auth")]
    )
    changes = dist_rules._changes(dist_rules.empty(), after, [path])
    assert [(change.path, change.after.target if change.after else None) for change in changes] == [
        (path, "sling-auth")
    ]


@pytest.mark.asyncio
async def test_a_release_that_fails_to_catalogue_stays_waiting(sessionmaker, monkeypatch) -> None:
    wafa = await _filing(sessionmaker, monkeypatch, projects=["casbin"])
    wafa.release.catalogue_release = mock.AsyncMock(side_effect=[None, "Project casbin not found"])
    outcome = await uncatalogued.file(uncatalogued.AdminFiler(wafa), "casbin", "jcasbin", "casbin", None)
    async with sessionmaker() as data:
        rows = await data.dist_held_release().all()
    assert outcome.done
    assert "Not filed" in outcome.message
    assert len(rows) == 1


def _admin(data: db.Session) -> mock.MagicMock:
    # The admins' writers with the held-release one real, so filing runs its own steps against
    # the database. The rule and release writers only record
    write = mock.MagicMock()
    write.authorisation.asf_uid = "system"
    wafa = mock.MagicMock()
    wafa.dist_rule.add = mock.AsyncMock()
    wafa.release.catalogue_release = mock.AsyncMock(return_value=None)
    wafa.release.archive = mock.AsyncMock(return_value=None)
    wafa.checks.dist_queue = mock.AsyncMock()
    wafa.dist_held = dist_held.FoundationAdmin(write, wafa, data)
    return wafa


async def _filing(sessionmaker, monkeypatch, projects: list[str], remap: str | None = None) -> mock.MagicMock:
    # Two waiting jcasbin releases in a database the filing code reads. The project and the rule
    # are really written, since filing asks the watcher where a release goes once they exist. The
    # release writer only records
    data = sessionmaker()
    data.add(sql.Committee(key="casbin", name="Casbin", is_podling=True))
    for key in projects:
        data.add(sql.Project(key=key, name=f"Apache {key}", committee_key="casbin"))
    if remap is not None:
        data.add(
            sql.DistRule(kind=sql.DistRuleKind.PROJECT_REMAP, committee="casbin", subproject="jcasbin", target=remap)
        )
    await data.commit()
    wafa = _admin(data)
    await wafa.dist_held.hold(
        "casbin", "jcasbin", "2.0.0", ["incubator/casbin/jcasbin-2.0.0/j-2.0.0-src.zip"], _RELEASED
    )
    await wafa.dist_held.hold(
        "casbin", "jcasbin", "2.1.0", ["incubator/casbin/jcasbin-2.1.0/j-2.1.0-src.zip"], _RELEASED
    )
    monkeypatch.setattr(uncatalogued.db, "session", sessionmaker)

    async def create(committee_key, name, project_key) -> None:
        async with sessionmaker() as other:
            other.add(sql.Project(key=str(project_key), name=name, committee_key=str(committee_key)))
            await other.commit()

    async def add_rule(kind, committee, subproject, pattern, target, note) -> None:
        async with sessionmaker() as other:
            other.add(sql.DistRule(kind=kind, committee=committee, subproject=subproject, target=target))
            await other.commit()

    wafa.project.create = mock.AsyncMock(side_effect=create)
    wafa.dist_rule.add = mock.AsyncMock(side_effect=add_rule)
    return wafa


def _commit(revision: int, changed: dict[str, str]) -> dict:
    return {
        "committer": "someone",
        "id": revision,
        "date": f"2026-12-01 10:00:0{revision % 10} +0000 (Tue, 01 Dec 2026)",
        "changed": {path: {"flags": flags} for path, flags in changed.items()},
    }


def _member(data: db.Session, committee_key: str) -> dist_held.CommitteeMember:
    write = mock.MagicMock()
    write.authorisation.asf_uid = "member"
    return dist_held.CommitteeMember(write, mock.MagicMock(), data, committee_key)


def _writer(data: db.Session) -> dist_held.FoundationAdmin:
    write = mock.MagicMock()
    write.authorisation.asf_uid = "system"
    return dist_held.FoundationAdmin(write, mock.MagicMock(), data)


async def _watching(sessionmaker, monkeypatch, on_dist: mock.AsyncMock, write: bool) -> mock.AsyncMock:
    # The dist watcher against a database, with its held-release writes real and dist itself
    # answered by on_dist. Returns the left-dist write, which still writes, to see when it's used
    monkeypatch.setattr(catalog.db, "session", sessionmaker)
    monkeypatch.setattr(catalog.svn, "path_exists", on_dist)
    monkeypatch.setattr(catalog.svn, "committed_by_atr", mock.AsyncMock(return_value=False))
    monkeypatch.setattr(catalog.config, "get", lambda: SimpleNamespace(DIST_CATALOG_WRITE=write))
    left_dist = mock.AsyncMock()

    @contextlib.asynccontextmanager
    async def write_as_system(_service) -> AsyncIterator[mock.MagicMock]:
        async with sessionmaker() as data:
            writer = _writer(data)
            left_dist.side_effect = writer.left_dist
            wadcs = mock.MagicMock()
            wadcs.dist_held_catalogued = writer.catalogued
            wadcs.dist_held_hold = writer.hold
            wadcs.dist_held_join = writer.join
            wadcs.dist_held_left_dist = left_dist
            wadcs.checks_dist_queue = mock.AsyncMock()
            yield wadcs

    monkeypatch.setattr(catalog.storage, "write_as_system", write_as_system)
    return left_dist
