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

"""Measures how much of the ASF's releasing goes through ATR.

Every figure is counted from the live tables, so a past quarter can be recounted at any
time. Each report is also kept as a dated file in the state directory, which is the only
history for the figures that describe the present and can't be recounted later.
"""

import collections
import dataclasses
import datetime
import enum
import re
import statistics
from collections.abc import Iterable, Sequence
from typing import Final

import aiofiles
import aiofiles.os
import sqlalchemy
import sqlmodel

import atr.attestable as attestable
import atr.db as db
import atr.models.safe as safe
import atr.models.schema as schema
import atr.models.sql as sql
import atr.paths as paths
import atr.util as util

# Raised whenever a field of the report changes, as a saved report with another version
# can't be read back into the models below.
SCHEMA_VERSION: Final = 1

# The quarter of the first release published through ATR, where the quarterly figures start.
_FIRST_QUARTER: Final = datetime.date(2025, 4, 1)

# Tooling's releases are tests of ATR itself, so they're left out of every figure.
_TOOLING_COMMITTEE_KEY: Final = "tooling"

# Results seeded for demonstrations, which no real check produced.
_DEMO_CHECKER: Final = "atr.tasks.checks.demo.seeded"

# Committees with less of their artifacts signed than this are counted as poorly covered.
_SIGNATURE_THRESHOLD: Final = 0.9

_SECONDS_PER_HOUR: Final = 3600

# Kept under the number of variables SQLite allows in one statement.
_HASHES_PER_QUERY: Final = 500
_HOURS_PER_DAY: Final = 24
_HOURS_PER_WEEK: Final = 168

_STATE_FILE: Final = re.compile(r"\d{4}-\d{2}-\d{2}\.json")


class BlockerKind(enum.StrEnum):
    INTEGRITY = "integrity"
    POLICY = "policy"
    OTHER = "other"


# Which kind of problem each checker's blockers report. A checker not listed here counts
# as OTHER, so a new checker shows up there until it's placed.
_BLOCKER_KINDS: Final[dict[str, BlockerKind]] = {
    "atr.tasks.checks.hashing.check": BlockerKind.INTEGRITY,
    "atr.tasks.checks.signature.check": BlockerKind.INTEGRITY,
    "atr.tasks.checks.license.files": BlockerKind.POLICY,
    "atr.tasks.checks.paths.check_errors": BlockerKind.POLICY,
    "atr.tasks.checks.paths.check_source": BlockerKind.POLICY,
}

# The path checker mostly enforces naming and layout, but it's also the one that notices
# an artifact with no signature or checksum beside it. Nothing can verify that artifact,
# so those blockers are integrity ones. They're only told apart by what the message says.
_PATH_ERRORS_CHECKER: Final = "atr.tasks.checks.paths.check_errors"
_UNVERIFIABLE_MESSAGES: Final[tuple[str, ...]] = (
    "Missing corresponding signature file",
    "Missing corresponding checksum file",
)


class Share(schema.Strict):
    """A count out of a total. The share is null when the total is zero."""

    count: int
    total: int
    share: float | None


class Quarter(schema.Strict):
    label: str
    start: datetime.date
    # True for the quarter still running, whose figures aren't final
    partial: bool
    # Releases published through ATR, out of every release dated in the quarter
    releases: Share
    committees: int
    # The busiest committee's releases, and the busiest three's, out of the ATR releases
    top_committee: Share
    top_three_committees: Share
    first_time_releases: int
    repeat_releases: int
    # Null for the partial quarter, where neither is settled yet
    retention: Share | None
    retention_committees: int | None


class Funnel(schema.Strict):
    active: int
    started: int
    published: int
    published_again: int


class PlatformShare(schema.Strict):
    platform: str
    releases: Share


class Features(schema.Strict):
    releases: int
    email_votes: Share
    trusted_votes: Share
    unset_votes: Share
    distributed: Share
    platforms: list[PlatformShare]
    sbom: Share


class CheckerBlockers(schema.Strict):
    checker: str
    kind: BlockerKind
    count: int


class Value(schema.Strict):
    # Releases with a blocker on any revision, split by whether one still applied to the
    # revision that was published. Unknown where no record of that revision's checks is kept
    blocked: Share
    fixed: Share
    open: Share
    unknown: Share
    integrity_blockers: int
    policy_blockers: int
    other_blockers: int
    checkers: list[CheckerBlockers]
    signatures: Share


class Median(schema.Strict):
    """A median in hours, and how many releases it covers. Null when it covers none."""

    hours: float | None
    releases: int


class PublishDelay(schema.Strict):
    """Releases by how long after the vote was resolved they were published."""

    within_hour: int
    within_day: int
    within_week: int
    longer: int


class Revisions(schema.Strict):
    median: float | None
    maximum: int | None
    releases: int


class Ignores(schema.Strict):
    rules: int
    projects: int


class SignatureSpread(schema.Strict):
    committees: int
    fully_covered: int
    below_threshold: int
    threshold: float


class Current(schema.Strict):
    """Counts of the present state, which can't be recounted for a past date."""

    drafts: int
    candidates: int
    previews: int
    started_unpublished: int
    live_tokens: int
    github_uploads_committees: int


class Detail(schema.Strict):
    # From the vote starting to the release, for every ATR release, then for each
    # committee's first and for its later ones
    resolved_to_release: Median
    first_resolved_to_release: Median
    later_resolved_to_release: Median
    publish_delay: PublishDelay
    top_level_releases: int
    podling_releases: int
    revisions: Revisions
    ignores: Ignores
    signature_spread: SignatureSpread
    current: Current


class Report(schema.Strict):
    schema_version: int = SCHEMA_VERSION
    generated: datetime.datetime
    quarters: list[Quarter]
    funnel: Funnel
    features: Features
    value: Value
    detail: Detail


@dataclasses.dataclass(frozen=True)
class _Committee:
    key: str
    is_podling: bool
    is_archived: bool
    archived: datetime.datetime | None
    github_uploads: bool


@dataclasses.dataclass(frozen=True)
class _Release:
    key: str
    project_key: str
    version: str
    committee: str
    phase: sql.ReleasePhase
    created: datetime.datetime
    released: datetime.datetime | None
    vote_started: datetime.datetime | None
    vote_resolved: datetime.datetime | None
    vote_mode: sql.VoteMode | None
    # Whether it was published through ATR, and whether an artifact that came through ATR
    # carries an SBOM
    through_atr: bool
    sbom: bool


@dataclasses.dataclass(frozen=True)
class _Blockers:
    # Per release that ever had a blocker, whether it was published with one still
    # applying. None where there's no record of what applied to its last revision
    published: dict[str, bool | None]
    # A checker can raise more than one kind of blocker, so it's counted per kind
    checkers: collections.Counter[tuple[str, BlockerKind]]


def blocker_kind(checker: str, message: str = "") -> BlockerKind:
    if (checker == _PATH_ERRORS_CHECKER) and any(text in message for text in _UNVERIFIABLE_MESSAGES):
        return BlockerKind.INTEGRITY
    return _BLOCKER_KINDS.get(checker, BlockerKind.OTHER)


async def compute(data: db.Session, now: datetime.datetime | None = None) -> Report:
    """Count every figure from the live tables, as of now."""
    if now is None:
        now = datetime.datetime.now(datetime.UTC)
    committees = await _committees(data)
    releases = await _releases(data, committees)
    counted = [release for release in releases if _is_counted(release, committees)]
    atr = sorted((release for release in counted if release.through_atr), key=_release_order)
    firsts = _first_releases(atr)
    funnel = _funnel(committees, releases, atr)
    signatures = await _signatures(data)
    return Report(
        generated=now,
        quarters=_quarters(counted, firsts, now),
        funnel=funnel,
        features=await _features(data, atr),
        value=_value(atr, await _blockers(data, atr), signatures),
        detail=Detail(
            resolved_to_release=_resolved_to_release(atr),
            first_resolved_to_release=_resolved_to_release([r for r in atr if firsts[r.committee].key == r.key]),
            later_resolved_to_release=_resolved_to_release([r for r in atr if firsts[r.committee].key != r.key]),
            publish_delay=_publish_delay(atr),
            top_level_releases=sum(1 for r in atr if not committees[r.committee].is_podling),
            podling_releases=sum(1 for r in atr if committees[r.committee].is_podling),
            revisions=await _revisions(data, atr),
            ignores=await _ignores(data),
            signature_spread=_signature_spread(signatures),
            current=await _current(data, committees, releases, funnel, now),
        ),
    )


def quarter_label(start: datetime.date) -> str:
    return f"{start.year} Q{(start.month - 1) // 3 + 1}"


def quarter_start(when: datetime.datetime) -> datetime.date:
    """The first day of the calendar quarter, in UTC, that a moment falls in."""
    when = when.astimezone(datetime.UTC)
    return datetime.date(when.year, 3 * ((when.month - 1) // 3) + 1, 1)


def quarter_starts(now: datetime.datetime) -> list[datetime.date]:
    """Every quarter from the first with an ATR release to the one now falls in."""
    last = quarter_start(now)
    starts: list[datetime.date] = []
    start = _FIRST_QUARTER
    while start <= last:
        starts.append(start)
        start = datetime.date(start.year + start.month // 10, (start.month + 3) % 12, 1)
    return starts


async def read(name: str) -> str:
    """The text of one saved report, by its file name."""
    async with aiofiles.open((paths.get_metrics_dir() / name).path, encoding="utf-8") as f:
        return await f.read()


async def save(report: Report) -> safe.StatePath:
    """Keep a report under its UTC date, replacing one already saved that day."""
    day = report.generated.astimezone(datetime.UTC).date()
    path = paths.get_metrics_dir() / f"{day.isoformat()}.json"
    await util.atomic_write_file(path.path, report.model_dump_json(indent=2))
    return path


async def saved() -> list[str]:
    """The file names of the saved reports, oldest first."""
    try:
        names = await aiofiles.os.listdir(paths.get_metrics_dir().path)
    except FileNotFoundError:
        return []
    return sorted(name for name in names if _STATE_FILE.fullmatch(name))


async def _blockers(data: db.Session, atr: Sequence[_Release]) -> _Blockers:
    via = sql.validate_instrumented_attribute
    release_keys = {release.key for release in atr}
    blocked: set[str] = set()
    checkers: collections.Counter[tuple[str, BlockerKind]] = collections.Counter()
    rows = await data.execute(
        sqlmodel.select(
            via(sql.CheckResult.release_key),
            via(sql.CheckResult.checker),
            via(sql.CheckResult.message),
        ).where(_is_real_blocker())
    )
    for release_key, checker, message in rows.all():
        if release_key in release_keys:
            blocked.add(release_key)
            checkers[(checker, blocker_kind(checker, message))] += 1
    published = {release.key: await _published_with_blocker(data, release) for release in atr if release.key in blocked}
    return _Blockers(published=published, checkers=checkers)


async def _committees(data: db.Session) -> dict[str, _Committee]:
    via = sql.validate_instrumented_attribute
    rows = await data.execute(
        sqlalchemy.select(
            via(sql.Committee.key),
            via(sql.Committee.is_podling),
            via(sql.Committee.is_archived),
            via(sql.Committee.archived),
            via(sql.Committee.github_oidc_enabled),
        ).where(via(sql.Committee.key) != _TOOLING_COMMITTEE_KEY)
    )
    return {
        key: _Committee(
            key=key, is_podling=is_podling, is_archived=is_archived, archived=archived, github_uploads=github_uploads
        )
        for key, is_podling, is_archived, archived, github_uploads in rows.all()
    }


async def _current(
    data: db.Session,
    committees: dict[str, _Committee],
    releases: Sequence[_Release],
    funnel: Funnel,
    now: datetime.datetime,
) -> Current:
    via = sql.validate_instrumented_attribute
    # A token's row outlives its expiry for a while, so only the unexpired ones are live
    live_tokens = await data.execute(
        sqlmodel.select(sqlalchemy.func.count())
        .select_from(sql.PersonalAccessToken)
        .where(via(sql.PersonalAccessToken.expires) > now)
    )
    phases = collections.Counter(release.phase for release in releases)
    return Current(
        drafts=phases[sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT],
        candidates=phases[sql.ReleasePhase.RELEASE_CANDIDATE],
        previews=phases[sql.ReleasePhase.RELEASE_PREVIEW],
        started_unpublished=funnel.started - funnel.published,
        live_tokens=live_tokens.scalar_one(),
        github_uploads_committees=sum(1 for committee in committees.values() if committee.github_uploads),
    )


async def _features(data: db.Session, atr: Sequence[_Release]) -> Features:
    via = sql.validate_instrumented_attribute
    total = len(atr)
    keys = {release.key for release in atr}
    rows = await data.execute(
        sqlmodel.select(via(sql.Distribution.release_key), via(sql.Distribution.platform))
        # One still being looked for, or one the release manager gave up waiting for,
        # isn't a distribution anybody can use
        .where(
            via(sql.Distribution.staging).is_(False),
            via(sql.Distribution.status) == sql.DistributionStatus.FOUND,
        )
        .distinct()
    )
    # A release on two platforms counts under both, so the platforms can add up to more
    # than the releases distributed at all
    platforms: dict[str, set[str]] = collections.defaultdict(set)
    for release_key, platform in rows.all():
        if release_key in keys:
            platforms[_platform_name(platform)].add(release_key)
    distributed = {release_key for found in platforms.values() for release_key in found}
    votes = collections.Counter(release.vote_mode for release in atr)
    return Features(
        releases=total,
        email_votes=_share(votes[sql.VoteMode.EMAIL], total),
        trusted_votes=_share(votes[sql.VoteMode.TRUSTED], total),
        unset_votes=_share(votes[None], total),
        distributed=_share(len(distributed), total),
        platforms=[
            PlatformShare(platform=name, releases=_share(len(found), total))
            for name, found in sorted(platforms.items(), key=lambda item: (-len(item[1]), item[0]))
        ],
        sbom=_share(sum(1 for release in atr if release.sbom), total),
    )


def _first_releases(atr: Sequence[_Release]) -> dict[str, _Release]:
    """Each committee's first ATR release, from releases already in date order."""
    firsts: dict[str, _Release] = {}
    for release in atr:
        firsts.setdefault(release.committee, release)
    return firsts


def _funnel(committees: dict[str, _Committee], releases: Sequence[_Release], atr: Sequence[_Release]) -> Funnel:
    active = {key for key, committee in committees.items() if not committee.is_archived}
    published = collections.Counter(release.committee for release in atr if release.committee in active)
    # A release still in flight counts as a start, as does one already published
    in_flight = {release.committee for release in releases if release.phase != sql.ReleasePhase.RELEASE}
    return Funnel(
        active=len(active),
        started=len((in_flight & active) | set(published)),
        published=len(published),
        published_again=sum(1 for count in published.values() if count >= 2),
    )


def _hours(start: datetime.datetime | None, end: datetime.datetime | None) -> float | None:
    if (start is None) or (end is None) or (end < start):
        return None
    return (end - start).total_seconds() / _SECONDS_PER_HOUR


async def _ignores(data: db.Session) -> Ignores:
    via = sql.validate_instrumented_attribute
    rows = await data.execute(
        sqlmodel.select(via(sql.CheckResultIgnore.project_key))
        .join(sql.Project, via(sql.Project.key) == via(sql.CheckResultIgnore.project_key))
        .where(via(sql.Project.committee_key).is_distinct_from(_TOOLING_COMMITTEE_KEY))
    )
    project_keys = [project_key for (project_key,) in rows.all()]
    return Ignores(rules=len(project_keys), projects=len(set(project_keys)))


def _is_counted(release: _Release, committees: dict[str, _Committee]) -> bool:
    """Whether a release is one of the published releases the figures are shares of."""
    if (release.phase != sql.ReleasePhase.RELEASE) or (release.released is None):
        return False
    # A release dated on or after its committee retired is left out, as the committee
    # was no longer releasing by then
    archived = committees[release.committee].archived
    return (archived is None) or (release.released < archived)


def _is_real_blocker() -> sqlalchemy.ColumnElement[bool]:
    via = sql.validate_instrumented_attribute
    return sqlmodel.and_(
        via(sql.CheckResult.status) == sql.CheckResultStatus.BLOCKER,
        via(sql.CheckResult.checker) != _DEMO_CHECKER,
    )


def _median(hours: Iterable[float | None]) -> Median:
    known = [value for value in hours if value is not None]
    return Median(hours=round(statistics.median(known), 2) if known else None, releases=len(known))


def _platform_name(platform: sql.DistributionPlatform) -> str:
    # Scoped and unscoped npm packages are published to the same place
    if platform == sql.DistributionPlatform.NPM_SCOPED:
        return sql.DistributionPlatform.NPM.value.name
    return platform.value.name


def _publish_delay(atr: Sequence[_Release]) -> PublishDelay:
    hours = [value for release in atr if (value := _resolved_hours(release)) is not None]
    within_hour = sum(1 for value in hours if value <= 1)
    within_day = sum(1 for value in hours if 1 < value <= _HOURS_PER_DAY)
    within_week = sum(1 for value in hours if _HOURS_PER_DAY < value <= _HOURS_PER_WEEK)
    return PublishDelay(
        within_hour=within_hour,
        within_day=within_day,
        within_week=within_week,
        longer=len(hours) - within_hour - within_day - within_week,
    )


async def _published_with_blocker(data: db.Session, release: _Release) -> bool | None:
    # The revision number on a result row is where the check first ran, not every revision
    # it applies to, so the rows alone can't say whether a blocker was still there at the
    # end. The checks listed for the last revision can.
    try:
        project_key = safe.ProjectKey(release.project_key)
        version_key = safe.VersionKey(release.version)
    except ValueError:
        return None
    checks = await attestable.latest_listed_checks(project_key, version_key)
    if checks is None:
        return None
    via = sql.validate_instrumented_attribute
    hashes = [check_hash for listed in checks.values() for check_hash in listed.values()]
    for start in range(0, len(hashes), _HASHES_PER_QUERY):
        found = await data.execute(
            sqlmodel.select(sqlalchemy.func.count())
            .select_from(sql.CheckResult)
            .where(
                _is_real_blocker(),
                via(sql.CheckResult.inputs_hash).in_(hashes[start : start + _HASHES_PER_QUERY]),
            )
        )
        if found.scalar_one():
            return True
    return False


def _quarter(
    start: datetime.date,
    partial: bool,
    counted: Sequence[_Release],
    firsts: dict[str, _Release],
) -> Quarter:
    atr = [release for release in counted if release.through_atr]
    committees = collections.Counter(release.committee for release in atr)
    busiest = [count for _committee, count in committees.most_common(3)]
    first_time = sum(1 for release in atr if firsts[release.committee].key == release.key)
    retention: Share | None = None
    returning: set[str] | None = None
    if not partial:
        # Committees that first published through ATR in an earlier quarter, so the figure
        # measures coming back and not arriving
        returning = {
            key
            for key, first in firsts.items()
            if (first.released is not None) and (quarter_start(first.released) < start)
        }
        theirs = [release for release in counted if release.committee in returning]
        retention = _share(sum(1 for release in theirs if release.through_atr), len(theirs))
    return Quarter(
        label=quarter_label(start),
        start=start,
        partial=partial,
        releases=_share(len(atr), len(counted)),
        committees=len(committees),
        top_committee=_share(sum(busiest[:1]), len(atr)),
        top_three_committees=_share(sum(busiest), len(atr)),
        first_time_releases=first_time,
        repeat_releases=len(atr) - first_time,
        retention=retention,
        retention_committees=None if (returning is None) else len(returning),
    )


def _quarters(counted: Sequence[_Release], firsts: dict[str, _Release], now: datetime.datetime) -> list[Quarter]:
    by_quarter: dict[datetime.date, list[_Release]] = collections.defaultdict(list)
    for release in counted:
        if release.released is not None:
            by_quarter[quarter_start(release.released)].append(release)
    current = quarter_start(now)
    return [_quarter(start, start == current, by_quarter[start], firsts) for start in quarter_starts(now)]


def _release_order(release: _Release) -> tuple[datetime.datetime, str]:
    return (release.released or release.created, release.key)


async def _releases(data: db.Session, committees: dict[str, _Committee]) -> list[_Release]:
    via = sql.validate_instrumented_attribute
    # An ATR release has a managed artifact, or was voted on in ATR. The second covers
    # releases published before their artifacts were recorded as managed. The artifact's
    # release link doesn't tell them apart, as catalogued artifacts are linked to their
    # release rows too.
    managed_rows = await data.execute(
        sqlmodel.select(
            via(sql.Artifact.project_key),
            via(sql.Artifact.version),
            sqlalchemy.func.count(sqlalchemy.func.nullif(via(sql.Artifact.sbom_path), "")),
        )
        .where(via(sql.Artifact.managed).is_(True))
        .group_by(via(sql.Artifact.project_key), via(sql.Artifact.version))
    )
    managed = {(project_key, version): sboms > 0 for project_key, version, sboms in managed_rows.all()}
    rows = await data.execute(
        sqlalchemy.select(
            via(sql.Release.key),
            via(sql.Release.project_key),
            via(sql.Release.version),
            via(sql.Project.committee_key),
            via(sql.Release.phase),
            via(sql.Release.created),
            via(sql.Release.released),
            via(sql.Release.vote_started),
            via(sql.Release.vote_resolved),
            via(sql.Release.vote_mode),
        ).join(sql.Project, via(sql.Project.key) == via(sql.Release.project_key))
    )
    return [
        _Release(
            key=key,
            project_key=project_key,
            version=version,
            committee=committee_key,
            phase=phase,
            created=created,
            released=released,
            vote_started=vote_started,
            vote_resolved=vote_resolved,
            vote_mode=vote_mode,
            through_atr=((project_key, version) in managed) or _voted_before_release(vote_started, released),
            sbom=managed.get((project_key, version), False),
        )
        for (
            key,
            project_key,
            version,
            committee_key,
            phase,
            created,
            released,
            vote_started,
            vote_resolved,
            vote_mode,
        ) in rows.all()
        if committee_key in committees
    ]


def _resolved_hours(release: _Release) -> float | None:
    # How long a vote stays open is mostly the minimum the committee sets, so it says
    # little about ATR. What follows the vote being resolved is ATR's own part.
    return _hours(release.vote_resolved, release.released)


def _resolved_to_release(atr: Sequence[_Release]) -> Median:
    return _median(_resolved_hours(release) for release in atr)


async def _revisions(data: db.Session, atr: Sequence[_Release]) -> Revisions:
    via = sql.validate_instrumented_attribute
    # The revisions themselves aren't kept once a release is published, but the counter
    # that numbered them is
    rows = await data.execute(
        sqlmodel.select(via(sql.RevisionCounter.release_key), via(sql.RevisionCounter.last_allocated_number))
    )
    keys = {release.key for release in atr}
    counts = [count for release_key, count in rows.all() if release_key in keys]
    return Revisions(
        median=statistics.median(counts) if counts else None,
        maximum=max(counts, default=None),
        releases=len(counts),
    )


def _share(count: int, total: int) -> Share:
    return Share(count=count, total=total, share=(count / total) if total else None)


def _signature_spread(signatures: dict[str, tuple[int, int]]) -> SignatureSpread:
    shares = [signed / total for signed, total in signatures.values() if total]
    return SignatureSpread(
        committees=len(shares),
        fully_covered=sum(1 for share in shares if share == 1),
        below_threshold=sum(1 for share in shares if share < _SIGNATURE_THRESHOLD),
        threshold=_SIGNATURE_THRESHOLD,
    )


async def _signatures(data: db.Session) -> dict[str, tuple[int, int]]:
    """Per committee, how many of its catalogued artifacts have a signature, and how many it has."""
    via = sql.validate_instrumented_attribute
    rows = await data.execute(
        sqlmodel.select(
            via(sql.Project.committee_key),
            sqlalchemy.func.count(via(sql.Artifact.signature_path)),
            sqlalchemy.func.count(),
        )
        .join(sql.Project, via(sql.Project.key) == via(sql.Artifact.project_key))
        .group_by(via(sql.Project.committee_key))
    )
    # A project with no committee has nowhere to be counted
    return {
        key: (signed, total)
        for key, signed, total in rows.all()
        if (key is not None) and (key != _TOOLING_COMMITTEE_KEY)
    }


def _value(atr: Sequence[_Release], blockers: _Blockers, signatures: dict[str, tuple[int, int]]) -> Value:
    total = len(atr)
    verdicts = collections.Counter(blockers.published.values())
    kinds: collections.Counter[BlockerKind] = collections.Counter()
    for (_checker, kind), count in blockers.checkers.items():
        kinds[kind] += count
    return Value(
        blocked=_share(len(blockers.published), total),
        fixed=_share(verdicts[False], total),
        open=_share(verdicts[True], total),
        unknown=_share(verdicts[None], total),
        integrity_blockers=kinds[BlockerKind.INTEGRITY],
        policy_blockers=kinds[BlockerKind.POLICY],
        other_blockers=kinds[BlockerKind.OTHER],
        checkers=[
            CheckerBlockers(checker=checker, kind=kind, count=count)
            for (checker, kind), count in sorted(blockers.checkers.items(), key=lambda item: (-item[1], item[0]))
        ],
        signatures=_share(
            sum(signed for signed, _total in signatures.values()), sum(total for _signed, total in signatures.values())
        ),
    )


def _voted_before_release(vote_started: datetime.datetime | None, released: datetime.datetime | None) -> bool:
    # A vote started after the release date belongs to a catalogued release that was only
    # tried out in ATR later, so it doesn't make it an ATR release. Some release dates
    # carry no time of day, so the two are compared as dates.
    if (vote_started is None) or (released is None):
        return False
    return vote_started.date() <= released.date()
