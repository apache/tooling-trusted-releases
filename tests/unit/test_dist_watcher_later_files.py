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
import sqlalchemy.ext.asyncio
import sqlalchemy.pool
import sqlmodel

import atr.config as config
import atr.constants as constants
import atr.db as db
import atr.models.safe as safe
import atr.models.sql as sql
import atr.principal as principal
import atr.shared.uncatalogued as uncatalogued
import atr.storage as storage
import atr.storage.writers.release as release
import atr.svn.catalog as catalog

_MAIN: Final[list[str]] = [f"source/Mail-SpamAssassin-4.0.3.{suffix}" for suffix in ("tar.bz2", "tar.gz", "zip")]
_RELEASED: Final[datetime.datetime] = datetime.datetime(2026, 12, 17, 14, 26, 1, tzinfo=datetime.UTC)
_RULES: Final[str] = "source/Mail-SpamAssassin-rules-4.0.3.r1941940.tgz"


@pytest.fixture
async def sessionmaker(monkeypatch, tmp_path) -> AsyncIterator[sqlalchemy.ext.asyncio.async_sessionmaker[db.Session]]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:", poolclass=sqlalchemy.pool.StaticPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(sqlmodel.SQLModel.metadata.create_all)
    maker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    monkeypatch.setattr(db, "session", maker)
    monkeypatch.setattr(config.get(), "DIST_CATALOG_WRITE", True)
    monkeypatch.setattr(config.get(), "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(catalog, "_committed_by_atr", mock.AsyncMock(return_value=False))
    monkeypatch.setattr(catalog, "_on_dist", mock.AsyncMock(side_effect=lambda path, _revision: "-rules-" not in path))
    async with maker() as data:
        data.add(sql.Committee(key="spamassassin", name="SpamAssassin"))
        data.add(sql.Project(key="spamassassin", name="Apache SpamAssassin", committee_key="spamassassin"))
        for pattern in ("source", "sources"):
            data.add(sql.DistRule(kind=sql.DistRuleKind.GROUPING_BUCKET, pattern=pattern, enabled=True))
        for subproject in ("Mail-SpamAssassin", "Mail-SpamAssassin-rules"):
            data.add(_remap(subproject))
        await data.commit()
    yield maker
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "commits",
    [[[*_MAIN, _RULES]], [_MAIN, [_RULES]], [[_RULES], _MAIN], [[name] for name in (*_MAIN, _RULES)]],
    ids=["together", "main-first", "rules-first", "one-by-one"],
)
async def test_a_release_gets_all_its_files_however_they_are_committed(sessionmaker, commits) -> None:
    for revision, names in enumerate(commits, 1):
        await _commit(revision, added=names)
    async with sessionmaker() as data:
        emails = await data.task(task_type=sql.TaskType.MESSAGE_SEND).all()
        checks = await data.task(task_type=sql.TaskType.DIST_CHECK).all()
        held = await data.dist_held_release().all()
    assert await _files(sessionmaker) == {"4.0.3": {*_MAIN, _RULES}}
    assert (len(emails), len(checks), len(held)) == (1, 1, 0)


@pytest.mark.asyncio
async def test_only_a_commit_with_more_files_queues_another_check_and_rebuild(sessionmaker) -> None:
    await _commit(1, added=_MAIN)
    await _drain_tasks(sessionmaker)
    await _commit(2, added=_MAIN)
    unchanged = await _drain_tasks(sessionmaker)
    await _commit(3, added=[_RULES])
    extended = await _drain_tasks(sessionmaker)
    assert unchanged == set()
    assert extended == {sql.TaskType.CATALOG_SITE_GENERATE, sql.TaskType.DIST_CHECK}


@pytest.mark.asyncio
async def test_a_draft_overtaken_by_two_names_is_wiped_once_and_catalogued(sessionmaker) -> None:
    await _release(sessionmaker, "4.0.3", sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
    await _commit(1, added=[*_MAIN, _RULES])
    assert await _files(sessionmaker) == {"4.0.3": {*_MAIN, _RULES}}


@pytest.mark.asyncio
async def test_two_names_keep_to_existing_versions_that_differ_in_case(sessionmaker) -> None:
    for version in ("4.1.0-RC1", "4.1.0-rc1"):
        await _release(sessionmaker, version, sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
    main, rules = "source/Mail-SpamAssassin-4.1.0-RC1.zip", "source/Mail-SpamAssassin-rules-4.1.0-rc1.tgz"
    await _commit(1, added=[main, rules])
    assert await _files(sessionmaker) == {"4.1.0-RC1": {main}, "4.1.0-rc1": {rules}}


@pytest.mark.asyncio
async def test_two_names_of_a_new_version_differing_in_case_make_one_release(sessionmaker) -> None:
    main, rules = "source/Mail-SpamAssassin-4.1.0-RC1.zip", "source/Mail-SpamAssassin-rules-4.1.0-rc1.tgz"
    await _commit(1, added=[main, rules])
    assert await _files(sessionmaker) == {"4.1.0-RC1": {main, rules}}


def test_projects_whose_release_keys_read_alike_are_not_merged() -> None:
    merged: dict[tuple[str, str], catalog.ResolvedRelease] = {}
    for project, version in (("spamassassin", "10-2.0.0-RC1"), ("spamassassin-10", "2.0.0-rc1")):
        found = catalog.ResolvedRelease(safe.ProjectKey(project), safe.VersionKey(version), [])
        catalog._merge(merged, found, is_new=True)
    assert len(merged) == 2


@pytest.mark.asyncio
async def test_a_file_moved_beside_an_added_one_is_recorded_where_it_went(sessionmaker) -> None:
    old, new = "old/source/Mail-SpamAssassin-4.0.3.zip", _MAIN[2]
    await _release(sessionmaker, "4.0.3", sql.ReleasePhase.RELEASE, [old])
    await _commit(1, added=[new, f"{new}.asc", _RULES], removed=["old/"])
    async with sessionmaker() as data:
        moved = await data.artifact(artifact_path=new.rpartition("/")[2]).demand(RuntimeError())
    assert await _files(sessionmaker) == {"4.0.3": {new, _RULES}}
    assert moved.signature_path == f"{moved.artifact_path}.asc"


@pytest.mark.asyncio
async def test_a_release_published_through_atr_is_not_extended(sessionmaker) -> None:
    await _release(sessionmaker, "4.0.3", sql.ReleasePhase.RELEASE, _MAIN, managed=True)
    await _commit(1, added=[_RULES])
    assert await _files(sessionmaker) == {"4.0.3": {*_MAIN}}


@pytest.mark.asyncio
async def test_a_failed_extension_leaves_nothing_behind_and_the_next_one_works(sessionmaker, monkeypatch) -> None:
    await _commit(1, added=_MAIN[:1])
    with monkeypatch.context() as patch:
        patch.setattr(release.catalog_site, "queue_regeneration", mock.AsyncMock(side_effect=RuntimeError))
        patch.setattr(catalog.log, "exception", mock.Mock())
        await _commit(2, added=_MAIN[1:2])
    assert await _files(sessionmaker) == {"4.0.3": {*_MAIN[:1]}}
    await _commit(3, added=_MAIN[2:])
    assert await _files(sessionmaker) == {"4.0.3": {_MAIN[0], _MAIN[2]}}


@pytest.mark.asyncio
async def test_a_waiting_release_stays_until_the_catalogue_has_every_file_of_it(sessionmaker) -> None:
    await _set_rules_remap(sessionmaker, False)
    await _commit(1, added=[*_MAIN, _RULES])
    await _set_rules_remap(sessionmaker, True)
    other = "source/Mail-SpamAssassin-rules-4.0.3.r1999999.tgz"
    await _commit(2, added=[other])
    waiting = await _waiting(sessionmaker)
    await _commit(3, added=[_RULES])
    assert (waiting, await _waiting(sessionmaker)) == (1, 0)
    assert await _files(sessionmaker) == {"4.0.3": {*_MAIN, _RULES, other}}


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["back-elsewhere", "back-after-a-move", "back-and-gone-again", "all-gone"])
async def test_filing_a_waiting_name_never_archives_the_rest_of_the_release(sessionmaker, history) -> None:
    here, there = _RULES, _RULES.replace("source/", "sources/")
    await _set_rules_remap(sessionmaker, False)
    await _commit(1, added=[*_MAIN, here])
    if history in ("back-after-a-move", "all-gone"):
        await _commit(2, added=[there], removed=[here])
        here, there = there, here
    await _commit(3, added=[], removed=[here, *(_MAIN if (history == "all-gone") else [])])
    await _set_rules_remap(sessionmaker, True)
    await _commit(4, added=[there])
    if history == "back-and-gone-again":
        await _commit(5, added=[], removed=[there])
    waiting = await _waiting(sessionmaker)
    authorisation = await principal.Authorisation(constants.SYSTEM_SERVICE_UID)
    async with sessionmaker() as data:
        filer = uncatalogued.AdminFiler(storage.WriteAsFoundationAdmin(storage.Write(authorisation, data), data))
        outcome = await uncatalogued.file(filer, "spamassassin", "Mail-SpamAssassin-rules", "spamassassin", None)
    async with sessionmaker() as data:
        filed = await data.release(version="4.0.3").demand(RuntimeError())
    assert (waiting, outcome.done, await _waiting(sessionmaker)) == (1, True, 0)
    assert not filed.is_archived
    await _commit(6, added=_MAIN)
    assert await _files(sessionmaker) == {"4.0.3": {*_MAIN, there}}


async def _commit(revision: int, added: list[str], removed: list[str] | None = None) -> None:
    changed = {f"release/spamassassin/{name}": {"flags": "A  "} for name in added}
    changed |= {f"release/spamassassin/{name}": {"flags": "D  "} for name in (removed or [])}
    date = f"2026-12-17 14:26:0{revision} +0000 (Thu, 17 Dec 2026)"
    await catalog.catalogue_commit({"id": revision, "committer": "example", "date": date, "changed": changed})


async def _drain_tasks(sessionmaker) -> set[sql.TaskType]:
    async with sessionmaker() as data:
        tasks = await data.task().all()
        for task in tasks:
            await data.delete(task)
        await data.commit()
    return {task.task_type for task in tasks}


async def _files(sessionmaker) -> dict[str, set[str]]:
    async with sessionmaker() as data:
        artifacts = await data.artifact(_unannounced=True).all()
    files: dict[str, set[str]] = {}
    for artifact in artifacts:
        directory = str(artifact.download_path_suffix).removeprefix("spamassassin/")
        files.setdefault(artifact.version, set()).add(f"{directory}/{artifact.artifact_path}")
    return files


async def _release(
    sessionmaker, version: str, phase: sql.ReleasePhase, names: list[str] | None = None, managed: bool = False
) -> None:
    key = f"spamassassin-{version}"
    async with sessionmaker() as data:
        data.add(
            sql.Release(
                key=key,
                project_key="spamassassin",
                cycle_key="spamassassin-default",
                version=version,
                phase=phase,
                created=_RELEASED,
            )
        )
        await data.flush()
        for name in names or []:
            directory, _, filename = name.rpartition("/")
            data.add(
                sql.Artifact(
                    project_key="spamassassin",
                    version=version,
                    artifact_path=filename,
                    release_key=key,
                    classification="source",
                    download_path_suffix=f"spamassassin/{directory}",
                    managed=managed,
                )
            )
        await data.commit()


def _remap(subproject: str) -> sql.DistRule:
    return sql.DistRule(
        kind=sql.DistRuleKind.PROJECT_REMAP,
        committee="spamassassin",
        subproject=subproject,
        target="spamassassin",
        enabled=True,
    )


async def _set_rules_remap(sessionmaker, enabled: bool) -> None:
    async with sessionmaker() as data:
        rule = await data.dist_rule(subproject="Mail-SpamAssassin-rules").demand(RuntimeError())
        rule.enabled = enabled
        await data.commit()


async def _waiting(sessionmaker) -> int:
    async with sessionmaker() as data:
        return len(await data.dist_held_release().all())
