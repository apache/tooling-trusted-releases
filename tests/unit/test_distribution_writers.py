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
import types
import unittest.mock as mock
from collections.abc import AsyncIterator

import pytest
import sqlalchemy
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.db as db
import atr.models.api as api
import atr.models.distribution as models_distribution
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage as storage
import atr.storage.outcome as outcome
import atr.storage.writers.distributions as distributions
import atr.storage.writers.project as project_writer

_CHECKSUM = "sha256:" + ("ab" * 32)
_MAVEN = sql.DistributionPlatform.MAVEN
_NAMESPACE = "org.apache.project"
_OTHER_CHECKSUM = "sha256:" + ("cd" * 32)
_PROJECT = safe.ProjectKey("project")
_RELEASE = safe.ReleaseKey("project-1.0.0")
_REPOSITORY = "https://repository.apache.org/content/repositories/orgapacheproject-1001"
_REPOSITORY_2 = "https://repository.apache.org/content/repositories/orgapacheproject-1002"
_UPLOADED = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)


@pytest.fixture
async def sqlite_sessionmaker() -> AsyncIterator[sqlalchemy.ext.asyncio.async_sessionmaker[db.Session]]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(sqlmodel.SQLModel.metadata.create_all)

    sessionmaker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    yield sessionmaker
    await engine.dispose()


@pytest.mark.asyncio
async def test_change_version_replaces_staging_row(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        data.add(_distribution("core", sql.DistributionStatus.FOUND, version="1.0", staging=True))
        await data.commit()

        await _release_manager(data).change_version(
            _RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", safe.VersionKey("1.0")
        )

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.version, row.staging, row.status) == ("1.0", False, sql.DistributionStatus.CHECKING)


@pytest.mark.asyncio
async def test_change_version_replaces_the_row(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING, retries=7))
        await data.commit()

        await _release_manager(data).change_version(
            _RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", safe.VersionKey("1.0")
        )

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.version, row.status, row.retries) == ("1.0", sql.DistributionStatus.CHECKING, 0)


@pytest.mark.asyncio
async def test_change_version_keeps_the_checksum(sqlite_sessionmaker) -> None:
    docker = sql.DistributionPlatform.DOCKER_HUB
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(
            _distribution(
                "project",
                sql.DistributionStatus.CHECKING,
                platform=docker,
                owner_namespace="library",
                checksum=_CHECKSUM,
            )
        )
        await data.commit()

        await _release_manager(data).change_version(
            _RELEASE, docker, "library", "project", "1.0.0", safe.VersionKey("1.0.0-jdk17")
        )

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.version, row.checksum) == ("1.0.0-jdk17", _CHECKSUM)


@pytest.mark.asyncio
async def test_check_drops_row_outside_finish_at_retry_limit(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, phase=sql.ReleasePhase.RELEASE)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING, retries=5))
        await data.commit()

        await _admin(data).check(str(_RELEASE), _MAVEN, _NAMESPACE, "core", "1.0.0")
        data.expire_all()

        assert await data.distribution(release_key=str(_RELEASE)).all() == []


@pytest.mark.asyncio
async def test_check_drops_staging_row_at_retry_limit(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING, staging=True, retries=5))
        await data.commit()

        await _admin(data).check(str(_RELEASE), _MAVEN, _NAMESPACE, "core", "1.0.0")
        data.expire_all()

        assert await data.distribution(release_key=str(_RELEASE)).all() == []


@pytest.mark.asyncio
async def test_check_finds_staged_row_as_a_release(sqlite_sessionmaker, monkeypatch) -> None:
    found = models_distribution.Metadata(
        api_url="https://api.example/core", result={}, upload_date=_UPLOADED, web_url=None
    )
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING, staging=True, retries=9))
        await data.commit()
        look_up = mock.AsyncMock(return_value=found)
        monkeypatch.setattr(distributions, "_look_up", look_up)

        await _admin(data).check(str(_RELEASE), _MAVEN, _NAMESPACE, "core", "1.0.0")
        data.expire_all()

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (look_up.await_args.args[1], row.staging, row.is_found) == (False, False, True)


@pytest.mark.asyncio
async def test_check_leaves_embargoed_release_alone(sqlite_sessionmaker, monkeypatch) -> None:
    async with sqlite_sessionmaker() as data:
        release = await _seed_release(data)
        release.expedited = True
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        await data.commit()
        look_up = mock.AsyncMock(return_value=None)
        monkeypatch.setattr(distributions, "_look_up", look_up)

        await _admin(data).check(str(_RELEASE), _MAVEN, _NAMESPACE, "core", "1.0.0")
        data.expire_all()

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (look_up.await_count, row.last_checked, row.retries) == (0, None, 0)


@pytest.mark.asyncio
async def test_check_leaves_row_ignored_during_lookup(sqlite_sessionmaker, monkeypatch) -> None:
    found = models_distribution.Metadata(
        api_url="https://api.example/core", result={}, upload_date=_UPLOADED, web_url=None
    )
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        await data.commit()

        async def ignore_during_lookup(*_args):
            await _release_manager(data).ignore(_RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", "Not built")
            return found

        monkeypatch.setattr(distributions, "_look_up", ignore_during_lookup)
        await _admin(data).check(str(_RELEASE), _MAVEN, _NAMESPACE, "core", "1.0.0")
        data.expire_all()

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.status, row.ignored_reason, row.upload_date) == (sql.DistributionStatus.IGNORED, "Not built", None)


@pytest.mark.asyncio
async def test_check_leaves_version_changed_during_lookup(sqlite_sessionmaker, monkeypatch) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        await data.commit()

        async def change_during_lookup(*_args):
            await _release_manager(data).change_version(
                _RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", safe.VersionKey("1.0")
            )
            return None

        monkeypatch.setattr(distributions, "_look_up", change_during_lookup)
        await _admin(data).check(str(_RELEASE), _MAVEN, _NAMESPACE, "core", "1.0.0")
        data.expire_all()

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.version, row.status, row.retries) == ("1.0", sql.DistributionStatus.CHECKING, 0)


@pytest.mark.asyncio
async def test_check_looks_up_row_outside_finish(sqlite_sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(distributions, "_look_up", mock.AsyncMock(return_value=None))
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        await data.commit()

        await _admin(data).check(str(_RELEASE), _MAVEN, _NAMESPACE, "core", "1.0.0")
        data.expire_all()

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert row.retries == 1


@pytest.mark.asyncio
async def test_check_now_makes_outstanding_rows_due(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING, retries=20, last_checked=_UPLOADED))
        data.add(_distribution("api", sql.DistributionStatus.FOUND, retries=1, last_checked=_UPLOADED))
        await data.commit()

        assert await _release_manager(data).check_now(_RELEASE) == 1

        rows = {row.package: row for row in await data.distribution(release_key=str(_RELEASE)).all()}
        assert (rows["core"].retries, rows["core"].last_checked) == (0, None)
        assert (rows["api"].retries, rows["api"].last_checked) == (1, _UPLOADED)


@pytest.mark.asyncio
async def test_check_records_found(sqlite_sessionmaker, monkeypatch) -> None:
    found = models_distribution.Metadata(
        api_url="https://api.example/core", result={}, upload_date=_UPLOADED, web_url="https://web.example/core"
    )
    monkeypatch.setattr(distributions, "_look_up", mock.AsyncMock(return_value=found))
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        await data.commit()

        await _admin(data).check(str(_RELEASE), _MAVEN, _NAMESPACE, "core", "1.0.0")
        data.expire_all()

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert row.status == sql.DistributionStatus.FOUND
        assert (row.upload_date, row.web_url) == (_UPLOADED, "https://web.example/core")
        assert row.last_checked is not None


@pytest.mark.asyncio
async def test_check_records_not_found(sqlite_sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(distributions, "_look_up", mock.AsyncMock(return_value=None))
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING, retries=2))
        await data.commit()

        await _admin(data).check(str(_RELEASE), _MAVEN, _NAMESPACE, "core", "1.0.0")
        data.expire_all()

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.status, row.retries) == (sql.DistributionStatus.CHECKING, 3)
        assert row.last_checked is not None


@pytest.mark.asyncio
async def test_check_without_a_namespace(sqlite_sessionmaker, monkeypatch) -> None:
    looked_up = mock.AsyncMock(return_value=None)
    monkeypatch.setattr(distributions, "_look_up", looked_up)
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(
            _distribution(
                "project", sql.DistributionStatus.CHECKING, platform=sql.DistributionPlatform.PYPI, owner_namespace=""
            )
        )
        await data.commit()

        await _admin(data).check(str(_RELEASE), sql.DistributionPlatform.PYPI, "", "project", "1.0.0")
        data.expire_all()

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert row.retries == 1
        assert looked_up.await_args.args[0].owner_namespace is None


@pytest.mark.asyncio
async def test_delete_refuses_an_outstanding_row(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        await data.commit()

        with pytest.raises(storage.AccessError):
            await _release_manager(data).delete_distribution(_RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0")

        assert len(await data.distribution(release_key=str(_RELEASE)).all()) == 1


@pytest.mark.asyncio
async def test_expect_for_release(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_expected("core"))
        data.add(_expected("image", version_pattern="{{VERSION}}-jdk17"))
        data.add(_expected("staged"))
        data.add(_distribution("staged", sql.DistributionStatus.FOUND, staging=True, upload_date=_UPLOADED))
        await data.commit()

        await _release_manager(data).expect_for_release_no_commit(_RELEASE)
        await data.commit()

        rows = {row.package: row for row in await data.distribution(release_key=str(_RELEASE)).all()}
        assert {package: row.version for package, row in rows.items()} == {
            "core": "1.0.0",
            "image": "1.0.0-jdk17",
            "staged": "1.0.0",
        }
        assert all(row.is_outstanding for row in rows.values())
        assert (rows["staged"].staging, rows["staged"].upload_date) == (True, _UPLOADED)
        assert not rows["core"].staging


@pytest.mark.asyncio
async def test_expect_for_release_carries_staged_rows(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_expected("core"))
        staged = {"staging": True, "upload_date": _UPLOADED}
        data.add(_distribution("core", sql.DistributionStatus.FOUND, version="1.0.0rc1", **staged))
        data.add(_distribution("extra", sql.DistributionStatus.FOUND, version="1.0.0rc1", **staged))
        data.add(_distribution("unseen", sql.DistributionStatus.CHECKING, staging=True))
        await data.commit()
        writer = _release_manager(data)

        await writer.expect_for_release_no_commit(_RELEASE)
        await data.commit()
        await writer.expect_for_release_no_commit(_RELEASE)
        await data.commit()

        rows = await data.distribution(release_key=str(_RELEASE)).all()
        # Everything recorded during compose is looked for, beside what the project expects
        assert sorted((row.package, row.version, row.staging, row.is_outstanding) for row in rows) == [
            ("core", "1.0.0", False, True),
            ("core", "1.0.0rc1", True, True),
            ("extra", "1.0.0rc1", True, True),
            ("unseen", "1.0.0", True, True),
        ]


@pytest.mark.asyncio
async def test_expect_for_release_looks_for_declared_rows(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(
            _distribution(
                "project",
                sql.DistributionStatus.DECLARED,
                platform=sql.DistributionPlatform.NPM,
                owner_namespace="",
                staging=True,
                checksum=_CHECKSUM,
            )
        )
        await data.commit()

        await _release_manager(data).expect_for_release_no_commit(_RELEASE)
        await data.commit()

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.status, row.staging, row.checksum) == (sql.DistributionStatus.CHECKING, True, _CHECKSUM)


@pytest.mark.asyncio
async def test_expected_add_across_platforms(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        packages = [
            *_packages(_MAVEN, _NAMESPACE, "core"),
            *_packages(sql.DistributionPlatform.PYPI, None, "example"),
            *_packages(sql.DistributionPlatform.DOCKER_HUB, None, "example"),
        ]

        added = await _release_manager(data).expected_add(_PROJECT, packages)

        assert added == 3
        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert {(row.platform, row.owner_namespace, row.package) for row in rows} == {
            (_MAVEN, _NAMESPACE, "core"),
            (sql.DistributionPlatform.PYPI, "", "example"),
            (sql.DistributionPlatform.DOCKER_HUB, "library", "example"),
        }


@pytest.mark.asyncio
async def test_expected_add_takes_each_package_pattern(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        packages = [
            *_packages(_MAVEN, _NAMESPACE, "core"),
            *_packages(_MAVEN, _NAMESPACE, "core", pattern="{{VERSION}}-jdk17"),
        ]

        added = await _release_manager(data).expected_add(_PROJECT, packages)

        assert added == 2
        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert {row.version_pattern for row in rows} == {"{{VERSION}}", "{{VERSION}}-jdk17"}


@pytest.mark.asyncio
async def test_expected_add_matches_pypi_names_in_any_case(sqlite_sessionmaker) -> None:
    pypi = sql.DistributionPlatform.PYPI
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(
            sql.ExpectedDistribution(
                project_key=str(_PROJECT), platform=pypi, owner_namespace="", package="Apache-Example"
            )
        )
        await data.commit()

        added = await _release_manager(data).expected_add(
            _PROJECT, _packages(pypi, None, "apache-example", "apache_example", "Apache.Example", "Other")
        )

        assert added == 1
        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert {row.package for row in rows} == {"Apache-Example", "other"}


@pytest.mark.asyncio
async def test_expected_add_as_admin(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        writer = _admin(data)
        writer._FoundationAdmin__asf_uid = "admin"
        writer._FoundationAdmin__write_as = mock.MagicMock()

        added = await writer.expected_add(_PROJECT, _packages(_MAVEN, _NAMESPACE, "core", "api"))

        assert added == 2
        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert {(row.package, row.created_by) for row in rows} == {("core", "admin"), ("api", "admin")}


@pytest.mark.asyncio
async def test_expected_add_checks_every_package_first(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        # The Maven package has no namespace, so the PyPI one before it must not be added either
        packages = [*_packages(sql.DistributionPlatform.PYPI, None, "example"), *_packages(_MAVEN, None, "core")]

        with pytest.raises(storage.AccessError):
            await _release_manager(data).expected_add(_PROJECT, packages)

        assert await data.expected_distribution(project_key=str(_PROJECT)).all() == []


@pytest.mark.asyncio
async def test_expected_add_docker_hub_requires_release_version(sqlite_sessionmaker) -> None:
    docker_hub = sql.DistributionPlatform.DOCKER_HUB
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        writer = _release_manager(data)

        with pytest.raises(storage.AccessError):
            await writer.expected_add(_PROJECT, _packages(docker_hub, None, "core", pattern="{{MAJOR_VERSION}}"))
        added = await writer.expected_add(_PROJECT, _packages(docker_hub, None, "core", pattern="{{VERSION}}-jdk17"))

        assert added == 1


@pytest.mark.asyncio
async def test_expected_add_from_latest_release(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_expected("core"))
        data.add(_distribution("core", sql.DistributionStatus.FOUND))
        data.add(_distribution("api", sql.DistributionStatus.FOUND))
        data.add(_distribution("tool", sql.DistributionStatus.FOUND, version="0.3"))
        data.add(_distribution("pending", sql.DistributionStatus.CHECKING))
        await data.commit()

        data.add(_expected("image", version_pattern="{{VERSION}}-jdk17"))
        data.add(_distribution("image", sql.DistributionStatus.FOUND, version="1.0.0-jdk17"))
        await data.commit()

        assert await _release_manager(data).expected_add_from_latest_release(_PROJECT) == 1

        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert {(row.package, row.version_pattern) for row in rows} == {
            ("core", "{{VERSION}}"),
            ("api", "{{VERSION}}"),
            ("image", "{{VERSION}}-jdk17"),
        }


@pytest.mark.asyncio
async def test_expected_add_requires_namespace(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)

        with pytest.raises(storage.AccessError):
            await _release_manager(data).expected_add(_PROJECT, _packages(_MAVEN, None, "core"))


@pytest.mark.asyncio
async def test_expected_add_skips_existing(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_expected("core"))
        await data.commit()
        packages = _packages(_MAVEN, _NAMESPACE, "core", "api", "api")

        added = await _release_manager(data).expected_add(_PROJECT, packages)

        assert added == 1
        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert {(row.package, row.version_pattern) for row in rows} == {("core", "{{VERSION}}"), ("api", "{{VERSION}}")}


@pytest.mark.asyncio
async def test_expected_remove(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_expected("core"))
        data.add(_expected("api"))
        await data.commit()

        await _release_manager(data).expected_remove(_PROJECT, _MAVEN, _NAMESPACE, "core", "{{VERSION}}")

        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert [row.package for row in rows] == ["api"]


@pytest.mark.asyncio
async def test_expected_replace(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_expected("core", created_by="alice"))
        data.add(_expected("gone"))
        await data.commit()
        given = [
            api.ProjectConfigDistributionArgs(platform="MAVEN", owner_namespace=_NAMESPACE, packages=["core", "api"]),
            api.ProjectConfigDistributionArgs(platform="PYPI", packages=["project"], version="{{VERSION}}.post1"),
        ]

        await _admin(data).expected_replace_no_commit(_PROJECT, given)
        await data.commit()

        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert {(row.platform.name, row.package, row.version_pattern, row.created_by) for row in rows} == {
            ("MAVEN", "core", "{{VERSION}}", "alice"),
            ("MAVEN", "api", "{{VERSION}}", None),
            ("PYPI", "project", "{{VERSION}}.post1", None),
        }


@pytest.mark.asyncio
async def test_expected_replace_keeps_a_pypi_name_spelled_differently(sqlite_sessionmaker) -> None:
    pypi = sql.DistributionPlatform.PYPI
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(
            sql.ExpectedDistribution(
                project_key=str(_PROJECT),
                platform=pypi,
                owner_namespace="",
                package="zope-interface",
                created_by="alice",
            )
        )
        await data.commit()
        given = [api.ProjectConfigDistributionArgs(platform="PYPI", packages=["zope.interface"])]

        await _admin(data).expected_replace_no_commit(_PROJECT, given)
        await data.commit()

        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert {(row.package, row.created_by) for row in rows} == {("zope-interface", "alice")}


@pytest.mark.asyncio
async def test_record_matches_a_pypi_name_spelled_differently(sqlite_sessionmaker) -> None:
    pypi = sql.DistributionPlatform.PYPI
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("zope-interface", sql.DistributionStatus.CHECKING, platform=pypi, owner_namespace=""))
        await data.commit()

        row, added = await _release_manager(data).record(
            _RELEASE,
            pypi,
            None,
            safe.PackageName("Zope.Interface"),
            safe.VersionKey("1.0.0"),
            False,
            False,
            _UPLOADED,
        )

        assert not added
        assert (row.package, row.status) == ("zope-interface", sql.DistributionStatus.FOUND)


@pytest.mark.asyncio
async def test_ignore_requires_reason_and_outstanding_row(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        data.add(_distribution("api", sql.DistributionStatus.FOUND))
        await data.commit()
        writer = _release_manager(data)

        with pytest.raises(storage.AccessError):
            await writer.ignore(_RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", "  ")
        with pytest.raises(storage.AccessError):
            await writer.ignore(_RELEASE, _MAVEN, _NAMESPACE, "api", "1.0.0", "Not needed")


@pytest.mark.asyncio
async def test_ignore_then_unignore(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING, retries=4, last_checked=_UPLOADED))
        await data.commit()
        writer = _release_manager(data)

        await writer.ignore(_RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", " Not built this time ")

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.status, row.ignored_by, row.ignored_reason) == (
            sql.DistributionStatus.IGNORED,
            "chair",
            "Not built this time",
        )

        await writer.unignore(_RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0")

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.status, row.ignored_by, row.ignored_reason) == (sql.DistributionStatus.CHECKING, None, None)
        assert (row.retries, row.last_checked) == (0, None)


@pytest.mark.asyncio
async def test_record_fills_in_default_namespace(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)

        await _release_manager(data).record(
            _RELEASE,
            sql.DistributionPlatform.DOCKER_HUB,
            None,
            safe.PackageName("project"),
            safe.VersionKey("1.0.0"),
            False,
            False,
            _UPLOADED,
        )

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert row.owner_namespace == "library"


@pytest.mark.asyncio
async def test_record_found_clears_ignore(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.IGNORED, ignored_by="chair", ignored_reason="Not built"))
        await data.commit()

        await _record(data, staging=False)

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.status, row.ignored_by, row.ignored_reason) == (sql.DistributionStatus.FOUND, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase",
    [sql.ReleasePhase.RELEASE_CANDIDATE, sql.ReleasePhase.RELEASE_PREVIEW, sql.ReleasePhase.RELEASE],
)
async def test_record_from_data_refuses_staging_outside_compose(sqlite_sessionmaker, phase) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, phase)
        dd = models_distribution.Data(
            platform=_MAVEN,
            owner_namespace=safe.OwnerNamespace(_NAMESPACE),
            package=safe.PackageName("core"),
            version=safe.VersionKey("1.0.0"),
            details=False,
        )

        with pytest.raises(storage.AccessError, match="only be recorded during compose") as exc_info:
            await _release_manager(data).record_from_data(_RELEASE, True, dd)

        assert exc_info.value.status == 409
        assert await data.distribution(release_key=str(_RELEASE)).all() == []


@pytest.mark.asyncio
async def test_record_from_data_compares_the_checksum(sqlite_sessionmaker, monkeypatch) -> None:
    _docker_hub_has(monkeypatch, _CHECKSUM)
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)

        with pytest.raises(storage.AccessError, match="not with the checksum") as exc_info:
            await _release_manager(data).record_from_data(_RELEASE, False, _docker_data(_OTHER_CHECKSUM))
        assert exc_info.value.status == 409
        assert await data.distribution(release_key=str(_RELEASE)).all() == []

        row, added, _metadata = await _release_manager(data).record_from_data(_RELEASE, False, _docker_data(_CHECKSUM))
        assert (added, row.status, row.checksum) == (True, sql.DistributionStatus.FOUND, _CHECKSUM)


@pytest.mark.asyncio
async def test_record_from_data_declares_what_staging_cannot_show(sqlite_sessionmaker, monkeypatch) -> None:
    fetch = mock.AsyncMock()
    monkeypatch.setattr(distributions.distribution, "json_from_distribution_platform", fetch)
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        writer = _release_manager(data)

        row, added, metadata = await writer.record_from_data(_RELEASE, True, _docker_data(None))
        assert (added, metadata, row.status, row.staging) == (True, None, sql.DistributionStatus.DECLARED, True)
        assert (row.last_checked, row.upload_date, row.is_staged, row.is_outstanding) == (None, None, False, False)

        # Recorded again, as a workflow run again would, this time with its checksum
        row, added, _metadata = await writer.record_from_data(_RELEASE, True, _docker_data(_CHECKSUM))
        assert (added, row.status, row.checksum) == (False, sql.DistributionStatus.DECLARED, _CHECKSUM)

        assert len(await data.distribution(release_key=str(_RELEASE)).all()) == 1
        fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_from_data_keeps_comparing_a_recorded_checksum(sqlite_sessionmaker, monkeypatch) -> None:
    _docker_hub_has(monkeypatch, _CHECKSUM)
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(
            _distribution(
                "project",
                sql.DistributionStatus.CHECKING,
                platform=sql.DistributionPlatform.DOCKER_HUB,
                owner_namespace="library",
                checksum=_OTHER_CHECKSUM,
            )
        )
        await data.commit()

        with pytest.raises(storage.AccessError, match="not with the checksum"):
            await _release_manager(data).record_from_data(_RELEASE, False, _docker_data(None))

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (row.status, row.checksum) == (sql.DistributionStatus.CHECKING, _OTHER_CHECKSUM)


@pytest.mark.asyncio
async def test_record_from_data_leaves_a_mismatch_pending_when_retrying(sqlite_sessionmaker, monkeypatch) -> None:
    _docker_hub_has(monkeypatch, _CHECKSUM)
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)

        row, added, metadata = await _release_manager(data).record_from_data(
            _RELEASE, False, _docker_data(_OTHER_CHECKSUM), allow_retries=True
        )

        assert (added, metadata) == (True, None)
        assert (row.status, row.checksum) == (sql.DistributionStatus.CHECKING, _OTHER_CHECKSUM)


@pytest.mark.asyncio
async def test_record_from_data_refuses_a_checksum_against_a_found_release(sqlite_sessionmaker) -> None:
    docker = sql.DistributionPlatform.DOCKER_HUB
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        data.add(_distribution("project", sql.DistributionStatus.FOUND, platform=docker, owner_namespace="library"))
        await data.commit()
        writer = _release_manager(data)

        with pytest.raises(storage.AccessError, match="already recorded as a release") as exc_info:
            await writer.record_from_data(_RELEASE, True, _docker_data(_CHECKSUM))
        assert exc_info.value.status == 409

        # Without a checksum there is nothing to set, and the call succeeds as before
        row, added, _metadata = await writer.record_from_data(_RELEASE, True, _docker_data(None))
        assert (added, row.status, row.checksum) == (False, sql.DistributionStatus.FOUND, None)


@pytest.mark.asyncio
async def test_record_from_data_refuses_an_algorithm_the_platform_does_not_publish(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)

        with pytest.raises(storage.AccessError, match="Docker Hub publishes only sha256 checksums") as exc_info:
            await _release_manager(data).record_from_data(_RELEASE, True, _docker_data("sha512:" + ("ab" * 64)))

        assert exc_info.value.status == 400
        assert await data.distribution(release_key=str(_RELEASE)).all() == []


@pytest.mark.asyncio
async def test_record_from_data_refuses_a_checksum_where_none_is_compared(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        dd = models_distribution.Data(
            platform=_MAVEN,
            owner_namespace=safe.OwnerNamespace(_NAMESPACE),
            package=safe.PackageName("core"),
            version=safe.VersionKey("1.0.0"),
            details=False,
            checksum=safe.Checksum(_CHECKSUM),
        )

        with pytest.raises(storage.AccessError, match="does not compare checksums on Maven Central") as exc_info:
            await _release_manager(data).record_from_data(_RELEASE, False, dd)

        assert exc_info.value.status == 400


@pytest.mark.asyncio
async def test_look_up_needs_the_checksum_to_be_published(monkeypatch) -> None:
    _docker_hub_has(monkeypatch, _CHECKSUM)

    assert await distributions._look_up(_docker_data(_OTHER_CHECKSUM), False) is None
    assert await distributions._look_up(_docker_data(_CHECKSUM), False) is not None
    assert await distributions._look_up(_docker_data(None), False) is not None


@pytest.mark.asyncio
async def test_record_staging_leaves_an_outstanding_row(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        await data.commit()

        _row, added = await _record(data, staging=True)

        (row,) = await data.distribution(release_key=str(_RELEASE)).all()
        assert (added, row.staging, row.status, row.api_url) == (False, False, sql.DistributionStatus.CHECKING, None)


@pytest.mark.asyncio
async def test_release_actions_refused_while_embargoed(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        release = await _seed_release(data)
        release.expedited = True
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        await data.commit()
        writer = _release_manager(data)

        with pytest.raises(storage.AccessError):
            await writer.ignore(_RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", "Not needed")
        with pytest.raises(storage.AccessError):
            await writer.change_version(_RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", safe.VersionKey("1.0"))
        with pytest.raises(storage.AccessError):
            await writer.check_now(_RELEASE)
        with pytest.raises(storage.AccessError):
            await writer.record_from_data(
                _RELEASE, False, _distribution("core", sql.DistributionStatus.CHECKING).distribution_data()
            )


@pytest.mark.asyncio
async def test_release_actions_require_finish_phase(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, phase=sql.ReleasePhase.RELEASE)
        data.add(_distribution("core", sql.DistributionStatus.CHECKING))
        data.add(_distribution("api", sql.DistributionStatus.IGNORED, ignored_by="chair", ignored_reason="Not built"))
        await data.commit()
        writer = _release_manager(data)

        with pytest.raises(storage.AccessError):
            await writer.ignore(_RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", "Not needed")
        with pytest.raises(storage.AccessError):
            await writer.unignore(_RELEASE, _MAVEN, _NAMESPACE, "api", "1.0.0")
        with pytest.raises(storage.AccessError):
            await writer.change_version(_RELEASE, _MAVEN, _NAMESPACE, "core", "1.0.0", safe.VersionKey("1.0"))
        with pytest.raises(storage.AccessError):
            await writer.check_now(_RELEASE)


@pytest.mark.asyncio
async def test_stage_from_repositories_refuses(sqlite_sessionmaker, monkeypatch) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        writer = _release_manager(data)

        _stage(monkeypatch, {_REPOSITORY: None})
        with pytest.raises(storage.AccessError, match="still open"):
            await writer.stage_from_repositories(_RELEASE, [_REPOSITORY])
        _stage(monkeypatch, {_REPOSITORY: []})
        with pytest.raises(storage.AccessError, match="no packages"):
            await writer.stage_from_repositories(_RELEASE, [_REPOSITORY])
        with pytest.raises(storage.AccessError, match="Enter the address"):
            await writer.stage_from_repositories(_RELEASE, [])

    async with sqlite_sessionmaker() as data:
        release = await data.release(key=str(_RELEASE)).demand(RuntimeError("no release"))
        release.phase = sql.ReleasePhase.RELEASE_PREVIEW
        await data.commit()
        _stage(monkeypatch, {_REPOSITORY: ["core"]})
        with pytest.raises(storage.AccessError, match="during compose"):
            await _release_manager(data).stage_from_repositories(_RELEASE, [_REPOSITORY])


@pytest.mark.asyncio
async def test_stage_from_repositories_replaces_the_last_one(sqlite_sessionmaker, monkeypatch) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        data.add(_distribution("by-hand", sql.DistributionStatus.FOUND, staging=True, upload_date=_UPLOADED))
        await data.commit()
        writer = _release_manager(data)
        _stage(monkeypatch, {_REPOSITORY: ["core", "old"], _REPOSITORY_2: ["by-hand", "core", "extra"]})

        assert await writer.stage_from_repositories(_RELEASE, [_REPOSITORY]) == 2
        assert await writer.stage_from_repositories(_RELEASE, [_REPOSITORY_2]) == 3

        rows = await data.distribution(release_key=str(_RELEASE)).all()
        assert sorted((row.package, row.staging_repository, row.is_staged) for row in rows) == [
            ("by-hand", _REPOSITORY_2, True),
            ("core", _REPOSITORY_2, True),
            ("extra", _REPOSITORY_2, True),
        ]
        core = next(row for row in rows if row.package == "core")
        assert core.web_url == f"{_REPOSITORY_2}/org/apache/project/core/1.0.0/"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "refused"),
    [(["core", "extra"], False), (["core"], True), (["core", "extra", "more"], True), (None, True)],
)
async def test_staging_repositories_ensure_unchanged(sqlite_sessionmaker, monkeypatch, now, refused) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data, sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        writer = _release_manager(data)
        _stage(monkeypatch, {_REPOSITORY: ["core", "extra"]})
        await writer.stage_from_repositories(_RELEASE, [_REPOSITORY])
        _stage(monkeypatch, {_REPOSITORY: now})

        if refused:
            with pytest.raises(storage.AccessError, match="has changed"):
                await writer.staging_repositories_ensure_unchanged(_RELEASE)
        else:
            await writer.staging_repositories_ensure_unchanged(_RELEASE)


@pytest.mark.asyncio
@pytest.mark.parametrize("sync_mode", ["merge", "full"])
async def test_upsert_config_leaves_expected_alone_unless_given(sqlite_sessionmaker, sync_mode) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_expected("core"))
        await data.commit()

        await _config_writer(data).upsert_config(
            api.ProjectConfigArgs(project_key="project", committee_key="project", sync_mode=sync_mode),
            sql.UpdateType.ASFYAML,
        )

        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert [row.package for row in rows] == ["core"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sync_mode", "given"), [("merge", None), ("full", {})])
async def test_upsert_config_removes_cycle_settings_only_in_full_mode(sqlite_sessionmaker, sync_mode, given) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        writer = _config_writer(data)

        await writer.upsert_config(
            api.ProjectConfigArgs(project_key="project", committee_key="project", sync_mode=sync_mode),
            sql.UpdateType.ASFYAML,
        )

        # No cycles block: merge mode leaves the cycle settings alone, and full mode gives none
        sync = writer._FoundationAdmin__write_as.policy.cycle_overrides_sync_no_commit
        if given is None:
            sync.assert_not_awaited()
        else:
            sync.assert_awaited_once_with(_PROJECT, given, asf_uid="system", update_type=sql.UpdateType.ASFYAML)


@pytest.mark.asyncio
async def test_upsert_config_replaces_expected(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        await _seed_release(data)
        data.add(_expected("core"))
        await data.commit()
        given = [api.ProjectConfigDistributionArgs(platform="pypi", packages=["project"])]

        await _config_writer(data).upsert_config(
            api.ProjectConfigArgs(project_key="project", committee_key="project", distributions=given),
            sql.UpdateType.ASFYAML,
        )

        rows = await data.expected_distribution(project_key=str(_PROJECT)).all()
        assert [(row.platform.name, row.package) for row in rows] == [("PYPI", "project")]


def _admin(data: db.Session) -> distributions.FoundationAdmin:
    writer = object.__new__(distributions.FoundationAdmin)
    writer._FoundationAdmin__data = data
    return writer


def _config_writer(data: db.Session) -> project_writer.FoundationAdmin:
    writer = object.__new__(project_writer.FoundationAdmin)
    writer._FoundationAdmin__data = data
    writer._FoundationAdmin__asf_uid = "system"
    writer._FoundationAdmin__write_as = types.SimpleNamespace(
        distributions=_admin(data),
        policy=types.SimpleNamespace(
            edit_no_commit=mock.AsyncMock(), cycle_overrides_sync_no_commit=mock.AsyncMock(return_value=[])
        ),
        append_to_audit_log=mock.MagicMock(),
    )
    return writer


def _distribution(
    package: str, status: sql.DistributionStatus, *, version: str = "1.0.0", **fields
) -> sql.Distribution:
    return sql.Distribution(
        release_key=str(_RELEASE),
        platform=fields.pop("platform", _MAVEN),
        owner_namespace=fields.pop("owner_namespace", _NAMESPACE),
        package=package,
        version=version,
        status=status,
        **fields,
    )


def _docker_data(checksum: str | None) -> models_distribution.Data:
    return models_distribution.Data(
        platform=sql.DistributionPlatform.DOCKER_HUB,
        package=safe.PackageName("project"),
        version=safe.VersionKey("1.0.0"),
        details=False,
        checksum=safe.Checksum(checksum) if checksum else None,
    )


def _docker_hub_has(monkeypatch, checksum: str) -> None:
    """Stand in for Docker Hub, which has the tag with this digest."""
    shown = {"tag_last_pushed": "2026-01-02T00:00:00Z", "digest": checksum, "images": []}
    fetch = mock.AsyncMock(return_value=outcome.Result(shown))
    monkeypatch.setattr(distributions.distribution, "json_from_distribution_platform", fetch)


def _expected(package: str, **fields) -> sql.ExpectedDistribution:
    return sql.ExpectedDistribution(
        project_key=str(_PROJECT), platform=_MAVEN, owner_namespace=_NAMESPACE, package=package, **fields
    )


def _packages(
    platform: sql.DistributionPlatform, owner_namespace: str | None, *names: str, pattern: str = ""
) -> list[models_distribution.ExpectedPackage]:
    namespace = safe.OwnerNamespace(owner_namespace) if owner_namespace else None
    return [models_distribution.ExpectedPackage(platform, namespace, safe.PackageName(name), pattern) for name in names]


async def _record(data: db.Session, *, staging: bool) -> tuple[sql.Distribution, bool]:
    return await _release_manager(data).record(
        _RELEASE,
        _MAVEN,
        safe.OwnerNamespace(_NAMESPACE),
        safe.PackageName("core"),
        safe.VersionKey("1.0.0"),
        staging,
        False,
        _UPLOADED,
        api_url="https://api.example/core",
        web_url="https://web.example/core",
    )


def _release_manager(data: db.Session) -> distributions.ReleaseManager:
    writer = object.__new__(distributions.ReleaseManager)
    writer._ReleaseManager__data = data
    writer._ReleaseManager__write = mock.MagicMock()
    writer._ReleaseManager__write_as = mock.MagicMock()
    writer._ReleaseManager__asf_uid = "chair"
    writer._ReleaseManager__committee_key = "project"
    return writer


def _stage(monkeypatch, holds: dict[str, list[str] | None]) -> None:
    """Stand in for the staging repositories, where None is one that is still open."""

    async def staged_repository(url: str) -> models_distribution.StagedRepository:
        names = holds[url]
        packages = [
            models_distribution.StagedPackage(
                _MAVEN, safe.OwnerNamespace(_NAMESPACE), safe.PackageName(name), safe.VersionKey("1.0.0")
            )
            for name in names or []
        ]
        return models_distribution.StagedRepository(
            url=url, final=names is not None, packages=packages, unrecordable=[]
        )

    monkeypatch.setattr(distributions.distribution, "staged_repository", staged_repository)


async def _seed_release(data: db.Session, phase: sql.ReleasePhase = sql.ReleasePhase.RELEASE_PREVIEW) -> sql.Release:
    committee = sql.Committee(key="project", name="Project", committee_members=["chair"], committers=["chair"])
    project = sql.Project(key="project", name="Project", committee=committee)
    release = sql.Release(
        key=str(_RELEASE),
        phase=phase,
        project=project,
        project_key=project.key,
        version="1.0.0",
        created=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
    )
    data.add(release)
    await data.commit()
    return release
