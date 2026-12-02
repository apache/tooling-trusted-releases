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

import pytest
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.catalog_site as catalog_site
import atr.constants as constants
import atr.db as db
import atr.metrics as metrics
import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths
import atr.tasks as tasks

_NOW = datetime.datetime(2025, 11, 15, 12, tzinfo=datetime.UTC)


def _when(year: int, month: int, day: int) -> datetime.datetime:
    return datetime.datetime(year, month, day, tzinfo=datetime.UTC)


def _release(
    data: db.Session,
    project: str,
    version: str,
    released: datetime.datetime | None,
    *,
    managed: bool,
    phase: sql.ReleasePhase = sql.ReleasePhase.RELEASE,
    vote_started: datetime.datetime | None = None,
) -> str:
    key = f"{project}-{version}"
    created = (released or _NOW) - datetime.timedelta(days=10)
    # Only a release that went through ATR has a vote start, unless a test gives it one
    if (vote_started is None) and managed and (released is not None):
        vote_started = released - datetime.timedelta(days=4)
    data.add(
        sql.Release(
            key=key,
            project_key=project,
            version=version,
            phase=phase,
            created=created,
            released=released,
            vote_started=vote_started,
            # Resolved two hours before the release, where there was a vote before it
            vote_resolved=(released - datetime.timedelta(hours=2))
            if (vote_started is not None) and (released is not None) and (vote_started < released)
            else None,
        )
    )
    # Catalogued artifacts are linked to their release row too, so only the flag tells them apart
    data.add(
        sql.Artifact(
            project_key=project, version=version, release_key=key, artifact_path=f"{key}.tar.gz", managed=managed
        )
    )
    return key


def _check(data: db.Session, release_key: str, revision: str, status: sql.CheckResultStatus, checker: str) -> str:
    inputs_hash = f"blake3:{release_key}-{revision}-{checker}"
    data.add(
        sql.CheckResult(
            release_key=release_key,
            revision_number=revision,
            checker=checker,
            inputs_hash=inputs_hash,
            created=_NOW,
            status=status,
            message="",
            data=None,
        )
    )
    return inputs_hash


def _checks_file(tmp_path, project: str, version: str, revision: str, hashes: list[str]) -> None:
    directory = tmp_path / "attestable" / project / version
    directory.mkdir(parents=True, exist_ok=True)
    checks = {"": {f"checker-{index}": check_hash for index, check_hash in enumerate(hashes)}}
    (directory / f"{revision}.checks.json").write_text(json.dumps({"version": 2, "checks": checks if hashes else {}}))


@pytest.fixture
async def database(monkeypatch, tmp_path):
    engine = sqlalchemy.ext.asyncio.create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "metrics.sqlite"))
    async with engine.begin() as connection:
        await connection.run_sync(sqlmodel.SQLModel.metadata.create_all)
    maker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    monkeypatch.setattr(db, "session", maker)
    monkeypatch.setattr(paths, "get_catalog_site_dir", lambda: safe.StatePath(tmp_path / "site"))
    monkeypatch.setattr(paths, "get_metrics_dir", lambda: safe.StatePath(tmp_path / "metrics"))
    monkeypatch.setattr(paths, "get_attestable_dir", lambda: safe.StatePath(tmp_path / "attestable"))
    async with maker() as data:
        data.add(sql.Committee(key="alpha", name="Alpha"))
        data.add(sql.Committee(key="beta", name="Beta", is_podling=True))
        data.add(sql.Committee(key="idle", name="Idle"))
        data.add(sql.Committee(key="retired", name="Retired", is_archived=True, archived=_when(2025, 8, 1)))
        data.add(sql.Committee(key="tooling", name="Tooling"))
        await data.flush()
        for key in ("alpha", "beta", "idle", "retired", "tooling"):
            data.add(sql.Project(key=key, name=f"Apache {key.title()}", committee_key=key))
        await data.flush()
        # Alpha adopts in 2025 Q2, then makes one release each way in Q3 and one outside ATR in Q4
        first = _release(data, "alpha", "1.0", _when(2025, 5, 10), managed=True)
        _release(data, "alpha", "1.1", _when(2025, 8, 1), managed=False)
        second = _release(data, "alpha", "2.0", _when(2025, 9, 30), managed=True)
        _release(data, "alpha", "2.1", _when(2025, 10, 1), managed=False)
        # Beta adopts in Q3, and has a draft open
        third = _release(data, "beta", "0.1", _when(2025, 7, 1), managed=True)
        _release(data, "beta", "0.2", None, managed=False, phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        # Retired has one release before it retired, and one catalogued as after
        _release(data, "retired", "1.0", _when(2025, 7, 31), managed=False)
        _release(data, "retired", "1.1", _when(2025, 8, 1), managed=False)
        _release(data, "tooling", "0.1", _when(2025, 8, 15), managed=True)
        await data.flush()
        blocker = sql.CheckResultStatus.BLOCKER
        note = sql.CheckResultStatus.NOTE
        # Fixed in the second revision
        _check(data, first, "00001", blocker, "atr.tasks.checks.hashing.check")
        fixed = _check(data, first, "00002", note, "atr.tasks.checks.hashing.check")
        # The revision made at publication lists nothing, so the one before it counts
        _checks_file(tmp_path, "alpha", "1.0", "00002", [fixed])
        _checks_file(tmp_path, "alpha", "1.0", "00003", [])
        # Still there in the last revision
        _check(data, second, "00001", note, "atr.tasks.checks.paths.check_source")
        # The second blocker is never looked at again, and still applies to the last revision
        still_there = _check(data, second, "00002", blocker, "atr.tasks.checks.paths.check_source")
        _check(data, second, "00002", blocker, "atr.tasks.checks.unknown.check")
        passed = _check(data, second, "00003", note, "atr.tasks.checks.license.files")
        _checks_file(tmp_path, "alpha", "2.0", "00003", [still_there, passed])
        # Seeded for demonstrations, so not a real blocker
        _check(data, third, "00001", blocker, "atr.tasks.checks.demo.seeded")
        await data.commit()
    yield maker
    await engine.dispose()


def test_quarters_are_calendar_quarters_in_utc() -> None:
    assert metrics.quarter_start(_when(2025, 3, 31)) == datetime.date(2025, 1, 1)
    assert metrics.quarter_start(_when(2025, 4, 1)) == datetime.date(2025, 4, 1)
    assert metrics.quarter_start(_when(2025, 12, 31)) == datetime.date(2025, 10, 1)
    # Late on 31 March in New York is already April, and so the second quarter, in UTC
    new_york = datetime.timezone(datetime.timedelta(hours=-4))
    assert metrics.quarter_start(datetime.datetime(2025, 3, 31, 22, tzinfo=new_york)) == datetime.date(2025, 4, 1)
    assert metrics.quarter_label(datetime.date(2025, 10, 1)) == "2025 Q4"


def test_quarters_run_from_the_first_to_the_current_one() -> None:
    starts = metrics.quarter_starts(_when(2026, 2, 1))
    assert starts == [
        datetime.date(2025, 4, 1),
        datetime.date(2025, 7, 1),
        datetime.date(2025, 10, 1),
        datetime.date(2026, 1, 1),
    ]


def test_unlisted_checkers_are_other() -> None:
    assert metrics.blocker_kind("atr.tasks.checks.hashing.check") == metrics.BlockerKind.INTEGRITY
    assert metrics.blocker_kind("atr.tasks.checks.unknown.check") == metrics.BlockerKind.OTHER


def test_path_errors_are_integrity_only_when_an_artifact_cannot_be_verified() -> None:
    checker = "atr.tasks.checks.paths.check_errors"
    unsigned = "a.tar.gz: Missing corresponding signature file (a.tar.gz.asc)"
    unsummed = "a.tar.gz: Missing corresponding checksum file (a.tar.gz.sha256 or a.tar.gz.sha512)"
    assert metrics.blocker_kind(checker, unsigned) == metrics.BlockerKind.INTEGRITY
    assert metrics.blocker_kind(checker, unsummed) == metrics.BlockerKind.INTEGRITY
    assert metrics.blocker_kind(checker, "KEYS: Disallowed file: KEYS") == metrics.BlockerKind.POLICY
    # The wording only matters for the path checker
    assert metrics.blocker_kind("atr.tasks.checks.unknown.check", unsigned) == metrics.BlockerKind.OTHER


async def test_only_the_current_quarter_is_partial(database) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    assert [(quarter.label, quarter.partial) for quarter in report.quarters] == [
        ("2025 Q2", False),
        ("2025 Q3", False),
        ("2025 Q4", True),
    ]


async def test_a_vote_in_atr_before_the_release_date_makes_an_atr_release(database) -> None:
    async with database() as data:
        # Voted on in ATR, though none of its artifacts is recorded as managed
        _release(data, "idle", "1.0", _when(2025, 9, 1), managed=False, vote_started=_when(2025, 8, 28))
        # Catalogued long before, and only tried out in ATR afterwards
        _release(data, "idle", "0.1", _when(2025, 5, 1), managed=False, vote_started=_when(2025, 9, 2))
        await data.commit()
        report = await metrics.compute(data, _NOW)
    assert report.features.releases == 4
    assert [quarter.releases.count for quarter in report.quarters] == [1, 3, 0]


async def test_unmanaged_unvoted_releases_and_tooling_are_not_atr_releases(database) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    # alpha 1.0 and 2.0, and beta 0.1. Tooling's managed release isn't one of them
    assert report.features.releases == 3
    assert [quarter.releases.count for quarter in report.quarters] == [1, 2, 0]
    assert [quarter.committees for quarter in report.quarters] == [1, 2, 0]
    assert report.detail.podling_releases == 1
    assert report.detail.top_level_releases == 2


async def test_releases_dated_after_a_committee_retired_are_not_counted(database) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    # Q3 holds alpha 1.1 and 2.0, beta 0.1 and retired 1.0. Retired 1.1 is dated the day
    # the committee retired, and tooling's release is never counted
    third = report.quarters[1]
    assert third.releases.total == 4
    assert third.releases.share == 0.5


async def test_funnel_counts_active_committees_by_how_far_they_got(database) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    funnel = report.funnel
    assert (funnel.active, funnel.started, funnel.published, funnel.published_again) == (3, 2, 2, 1)
    assert report.detail.current.drafts == 1
    assert report.detail.current.started_unpublished == 0


async def test_retention_covers_committees_that_adopted_in_an_earlier_quarter(database) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    second, third, fourth = report.quarters
    # Nobody had adopted before the first quarter, so there's nothing to take a share of
    assert second.retention_committees == 0
    assert second.retention is not None
    assert (second.retention.count, second.retention.total, second.retention.share) == (0, 0, None)
    # Only alpha had adopted before Q3, where it made one release each way. Beta adopted
    # in Q3 itself, so its release there doesn't count
    assert third.retention_committees == 1
    assert third.retention is not None
    assert (third.retention.count, third.retention.total, third.retention.share) == (1, 2, 0.5)
    assert fourth.retention is None
    assert fourth.retention_committees is None


async def test_first_and_repeat_releases_split_by_committee(database) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    assert [(quarter.first_time_releases, quarter.repeat_releases) for quarter in report.quarters] == [
        (1, 0),
        (1, 1),
        (0, 0),
    ]


async def test_blockers_split_into_fixed_and_still_open(database) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    value = report.value
    assert (value.blocked.count, value.fixed.count, value.open.count, value.unknown.count) == (2, 1, 1, 0)
    assert value.fixed.total == 3
    assert (value.integrity_blockers, value.policy_blockers, value.other_blockers) == (1, 1, 1)
    assert "atr.tasks.checks.demo.seeded" not in {checker.checker for checker in value.checkers}


async def test_a_blocked_release_with_no_checks_file_is_not_judged(database, tmp_path) -> None:
    for name in ("00002.checks.json", "00003.checks.json"):
        (tmp_path / "attestable" / "alpha" / "1.0" / name).unlink()
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    value = report.value
    assert (value.blocked.count, value.fixed.count, value.open.count, value.unknown.count) == (2, 0, 1, 1)


async def test_time_to_publish_runs_from_the_vote_being_resolved(database) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    detail = report.detail
    assert (detail.resolved_to_release.hours, detail.resolved_to_release.releases) == (2.0, 3)
    assert detail.first_resolved_to_release.releases == 2
    assert detail.later_resolved_to_release.releases == 1
    delay = detail.publish_delay
    assert (delay.within_hour, delay.within_day, delay.within_week, delay.longer) == (0, 3, 0, 0)


async def test_a_report_is_saved_under_its_date_and_replaced_on_the_same_day(database, tmp_path) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    await metrics.save(report)
    await metrics.save(report.model_copy(update={"generated": _NOW + datetime.timedelta(hours=1)}))
    assert await metrics.saved() == ["2025-11-15.json"]
    document = json.loads((tmp_path / "metrics" / "2025-11-15.json").read_text())
    assert document["schema_version"] == 1
    assert document["generated"] == "2025-11-15T13:00:00Z"
    assert metrics.Report.model_validate_json(await metrics.read("2025-11-15.json")).features.releases == 3


async def test_a_full_rebuild_without_a_report_writes_no_metrics(database, tmp_path) -> None:
    async with database() as data:
        await catalog_site.generate_all(data)
    assert (tmp_path / "site" / "index.html").is_file()
    assert not (tmp_path / "site" / "metrics").exists()


async def test_a_full_rebuild_republishes_every_saved_report_and_keeps_them(database, tmp_path) -> None:
    async with database() as data:
        earlier = await metrics.compute(data, _NOW - datetime.timedelta(days=7))
        latest = await metrics.compute(data, _NOW)
        await metrics.save(earlier)
        await metrics.save(latest)
        site = tmp_path / "site"
        (site / "gone").mkdir(parents=True)
        await catalog_site.generate_all(data)
        # A second rebuild finds the directory already there, which is when the prune would take it
        await catalog_site.generate_all(data)
    assert not (site / "gone").exists()
    published = site / "metrics"
    assert sorted(path.name for path in published.iterdir()) == [
        "2025-11-08.json",
        "2025-11-15.json",
        "detail.html",
        "index.html",
        "metrics.json",
    ]
    assert json.loads((published / "metrics.json").read_text()) == json.loads(latest.model_dump_json())
    assert json.loads((published / "2025-11-08.json").read_text()) == json.loads(earlier.model_dump_json())


async def test_only_distributions_the_platform_shows_are_counted(database) -> None:
    async with database() as data:
        for release_key, status in (
            ("alpha-1.0", sql.DistributionStatus.FOUND),
            ("alpha-2.0", sql.DistributionStatus.CHECKING),
            ("beta-0.1", sql.DistributionStatus.IGNORED),
        ):
            data.add(
                sql.Distribution(
                    release_key=release_key,
                    platform=sql.DistributionPlatform.MAVEN,
                    package="example",
                    version="1",
                    status=status,
                )
            )
        await data.commit()
        report = await metrics.compute(data, _NOW)
    assert report.features.distributed.count == 1
    assert [platform.releases.count for platform in report.features.platforms] == [1]


async def test_a_saved_report_of_another_version_is_not_rendered(database, tmp_path) -> None:
    async with database() as data:
        report = await metrics.compute(data, _NOW)
    await metrics.save(report.model_copy(update={"schema_version": metrics.SCHEMA_VERSION + 1}))
    assert await catalog_site.publish_metrics() is False
    assert (tmp_path / "site" / "metrics" / "metrics.json").is_file()
    assert not (tmp_path / "site" / "metrics" / "index.html").exists()


async def test_the_task_publishes_a_report_and_schedules_its_successor(database, tmp_path) -> None:
    queued = await tasks.metrics_report(constants.SYSTEM_SERVICE_UID, schedule_next=True)
    handler = tasks.resolve(sql.TaskType.METRICS_REPORT)
    assert await handler(queued.task_args) is None
    # The first report is what puts the link on the front page
    assert "metrics/index.html" in (tmp_path / "site" / "index.html").read_text()
    today = datetime.datetime.now(datetime.UTC).date().isoformat()
    assert f"{today}.json" in await metrics.saved()
    assert (tmp_path / "site" / "metrics" / "index.html").is_file()
    assert (tmp_path / "site" / "metrics" / f"{today}.json").is_file()
    async with database() as data:
        scheduled = [task for task in await data.task(task_type=sql.TaskType.METRICS_REPORT).all() if task.scheduled]
    assert len(scheduled) == 1
    assert scheduled[0].scheduled - datetime.datetime.now(datetime.UTC) > datetime.timedelta(days=6)


async def test_a_failed_report_still_has_a_successor(database, monkeypatch) -> None:
    async def broken(data: db.Session) -> metrics.Report:
        raise ValueError("no figures")

    monkeypatch.setattr(metrics, "compute", broken)
    handler = tasks.resolve(sql.TaskType.METRICS_REPORT)
    with pytest.raises(ValueError, match="no figures"):
        await handler({"asf_uid": constants.SYSTEM_SERVICE_UID, "next_schedule_seconds": 60})
    async with database() as data:
        assert len(await data.task(task_type=sql.TaskType.METRICS_REPORT).all()) == 1
