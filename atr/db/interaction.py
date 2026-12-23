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
import asyncio
import dataclasses
import datetime
import enum
from collections.abc import Sequence
from typing import Final, Literal, NamedTuple

import packaging.version as version
import pydantic
import sqlalchemy
import sqlalchemy.orm as orm
import sqlmodel

import atr.attestable as attestable
import atr.config as config
import atr.constants as constants
import atr.cycles as cycles
import atr.db as db
import atr.errors as errors
import atr.jwtoken as jwtoken
import atr.ldap as ldap
import atr.log as log
import atr.models.github as github
import atr.models.results as results
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.validation as validation
import atr.principal as principal
import atr.upload_restrictions as upload_restrictions
import atr.user as user
import atr.util as util
import atr.web as web

# Committees allowed to make automated releases for testing, with no opt-in or signing key
CI_BUILDS_TEST_COMMITTEES: Final[frozenset[str]] = frozenset({"test", "tooling"})
# Infra-provided service account with permission to run ATR workflows
# audit_guidance required actor for ATR distribution workflows; must not be used for project TP workflows.
GITHUB_TRUSTED_ROLE_NID: Final[int] = 254436773
GITHUB_TRUSTED_ROLE_REPOSITORY: Final[str] = "apache/tooling-actions"
PENDING_QUARANTINE_VOTE_BLOCK_MESSAGE: Final[str] = (
    "Archive validation is still in progress. Please wait for it to complete before starting a vote."
)

_ATR_DEV_VOTE_RESOLUTION_BYPASS_HOST: Final[str] = "tooling-vm-ec2-de.apache.org"
_NO_EXPECTED_VOTE_ROUND: Final[object] = object()
_TOOLING_COMMITTEE_KEY: Final[str] = "tooling"
_VOTED_PHASES: Final[frozenset[sql.ReleasePhase]] = frozenset(
    {sql.ReleasePhase.RELEASE_PREVIEW, sql.ReleasePhase.RELEASE}
)


class ApacheUserMissingError(RuntimeError):
    def __init__(self, message: str, fingerprint: str | None, primary_uid: str | None) -> None:
        super().__init__(message)
        self.fingerprint = fingerprint
        self.primary_uid = primary_uid


class AutomatedReleaseSigningKey(NamedTuple):
    committee: sql.Committee
    fingerprint: str
    created: datetime.datetime | None


class InteractionError(RuntimeError):
    pass


class PublicKeyError(RuntimeError):
    pass


class ReleasePolicyNotFoundError(RuntimeError):
    pass


class CheckCount(NamedTuple):
    primary_rel_path: str | None
    checker: str
    status: sql.CheckResultStatus
    member: bool
    total: int


class ChecksTally(NamedTuple):
    counts: list[CheckCount]
    results: list[sql.CheckResult]


class TrustedProjectPhase(enum.Enum):
    COMPOSE = "compose"
    VOTE = "vote"
    FINISH = "finish"


@dataclasses.dataclass
class TrustedVoteSummary:
    binding_votes_yes: int = 0
    binding_votes_no: int = 0
    binding_votes_abstain: int = 0
    non_binding_votes_yes: int = 0
    non_binding_votes_no: int = 0
    non_binding_votes_abstain: int = 0

    @property
    def binding_votes(self) -> int:
        return self.binding_votes_yes + self.binding_votes_no + self.binding_votes_abstain

    @property
    def non_binding_votes(self) -> int:
        return self.non_binding_votes_yes + self.non_binding_votes_no + self.non_binding_votes_abstain


@dataclasses.dataclass(frozen=True, kw_only=True)
class TrustedBallotDetail:
    cast_at: datetime.datetime
    choice: sql.VoteChoice
    comment: str
    is_binding: bool
    receipt_message_id: str
    revision_number_at_cast: safe.RevisionNumber
    status_label: str
    voter_asf_uid: str
    voter_fullname: str
    vote_round: int | None


async def all_releases(project: sql.Project) -> list[sql.Release]:
    """Get all releases for the project, sorted by version."""
    query = sqlmodel.select(sql.Release).where(sql.Release.project_key == project.key)

    results = []
    async with db.session() as data:
        for result in (await data.execute(query)).all():
            release = result[0]
            results.append(release)

    for release in results:
        db.set_committed_value(release, "project", project)

    try:
        # This rejects any non PEP 440 versions
        results.sort(key=lambda r: version.Version(r.version), reverse=True)
    except Exception as e:
        # Usually packaging.version.InvalidVersion
        if not isinstance(e, version.InvalidVersion):
            log.warning(f"Error sorting releases: {type(e)}: {e!s}")

        def sort_key(release: sql.Release) -> tuple[tuple[int, int | str], ...]:
            parts = []
            v = release.version.replace("+", ".").replace("-", ".")
            for part in v.split("."):
                try:
                    # Numeric parts: (0, number) to sort before strings
                    parts.append((0, int(part)))
                except ValueError:
                    # String parts: (1, string) to sort after numbers
                    parts.append((1, part))
            return tuple(parts)

        results.sort(key=sort_key, reverse=True)
    return results


async def catalog_version_rows(
    data: db.Session, project_key: str, *, is_archived: bool | None = None
) -> list[tuple[str, datetime.datetime | None, int | None, int]]:
    via = sql.validate_instrumented_attribute
    released = sqlalchemy.func.coalesce(via(sql.Release.released), via(sql.Release.created))
    query = (
        sqlalchemy.select(
            via(sql.Artifact.version),
            sqlalchemy.func.max(released),
            sqlalchemy.func.max(via(sql.Artifact.svn_revision)),
            sqlalchemy.func.count(),
        )
        .select_from(sql.Artifact)
        .outerjoin(sql.Release, via(sql.Release.key) == via(sql.Artifact.release_key))
        .where(via(sql.Artifact.project_key) == project_key)
        .where(db.catalogued_artifact())
        .group_by(via(sql.Artifact.version))
    )
    if is_archived is not None:
        archived = sqlalchemy.func.coalesce(sqlalchemy.func.min(via(sql.Release.is_archived)), True)
        query = query.having(archived == is_archived)
    rows = await data.execute(query)
    return [(row[0], row[1], row[2], row[3]) for row in rows.all()]


async def certificate_artifact_counts(data: db.Session, fingerprints: list[str]) -> dict[str, int]:
    # How many catalogued artifacts each certificate has signed, keyed by certificate fingerprint.
    # An artifact is attributed to the key which signed it, so counting per certificate has to go
    # through SigningKey or everything signed by a subkey is left out.
    if not fingerprints:
        return {}
    via = sql.validate_instrumented_attribute
    count_rows = await data.execute(
        sqlalchemy.select(
            via(sql.SigningKey.certificate_fingerprint),
            sqlalchemy.func.count(),
        )
        .select_from(sql.Artifact)
        .join(sql.SigningKey, via(sql.SigningKey.fingerprint) == via(sql.Artifact.key_fingerprint))
        .where(via(sql.SigningKey.certificate_fingerprint).in_(fingerprints))
        .group_by(via(sql.SigningKey.certificate_fingerprint))
    )
    return {fingerprint: count for fingerprint, count in count_rows.all()}


async def automated_release_signing_committees(caller_data: db.Session | None = None) -> frozenset[str]:
    """Get all automated release signing committees."""
    keys = await automated_release_signing_keys(caller_data)
    return frozenset(key.committee.key for key in keys) | CI_BUILDS_TEST_COMMITTEES


async def automated_release_signing_key_held(committee_key: str, caller_data: db.Session | None = None) -> bool:
    keys = await automated_release_signing_keys(caller_data)
    return any(key.committee.key == committee_key for key in keys)


async def automated_release_signing_keys(caller_data: db.Session | None = None) -> list[AutomatedReleaseSigningKey]:
    async with db.ensure_session(caller_data) as data:
        via = sql.validate_instrumented_attribute
        query = (
            sqlmodel.select(
                sql.Committee,
                sql.SigningCertificate.fingerprint,
                sql.SigningCertificate.primary_declared_uid,
                sql.SigningKey.created,
            )
            .options(
                orm.load_only(
                    via(sql.Committee.key),
                    via(sql.Committee.name),
                    via(sql.Committee.is_podling),
                    via(sql.Committee.mail_domain),
                )
            )
            .select_from(sql.SigningCertificate)
            .join(sql.KeyLink, via(sql.KeyLink.key_fingerprint) == via(sql.SigningCertificate.fingerprint))
            .join(sql.Committee, via(sql.Committee.key) == via(sql.KeyLink.committee_key))
            .outerjoin(
                sql.SigningKey,
                sqlalchemy.and_(
                    via(sql.SigningKey.fingerprint) == via(sql.SigningCertificate.fingerprint),
                    via(sql.SigningKey.is_primary).is_(True),
                ),
            )
            .where(
                sqlalchemy.and_(
                    sqlalchemy.or_(
                        *(
                            via(sql.SigningCertificate.primary_declared_uid).like(f"%{label}%")
                            for label in util.AUTOMATED_RELEASE_SIGNING_LABELS
                        )
                    ),
                    via(sql.SigningCertificate.primary_declared_uid).like("%private@%.apache.org%"),
                    via(sql.SigningCertificate.deleted).is_(None),
                )
            )
        )
        result = await data.execute(query)
        return [
            AutomatedReleaseSigningKey(committee, fingerprint, created)
            for committee, fingerprint, uid, created in result.all()
            if util.is_automated_release_signing_uid(uid, committee.key, committee.list_domain)
        ]


async def ballot_email_choices(
    release_key: str,
    caller_data: db.Session | None = None,
) -> dict[tuple[str, str], sql.VoteChoice]:
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.BallotPaper)
            .where(sql.BallotPaper.release_key == release_key)
            .where(sql.BallotPaper.vote_mode == sql.VoteMode.EMAIL)
        )
        result = await data.execute(query)
        return {(ballot.receipt_message_id, ballot.voter_asf_uid): ballot.choice for ballot in result.scalars().all()}


async def ballot_receipt_message_ids(
    release_key: str,
    vote_seq: int,
    caller_data: db.Session | None = None,
) -> set[str]:
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.BallotPaper.receipt_message_id)
            .where(sql.BallotPaper.release_key == release_key)
            .where(sql.BallotPaper.vote_seq == vote_seq)
            .where(sql.BallotPaper.vote_mode == sql.VoteMode.TRUSTED)
            .where(via(sql.BallotPaper.receipt_message_id).is_not(None))
            .where(sql.BallotPaper.receipt_message_id != "")
        )
        result = await data.execute(query)
        return {message_id for message_id in result.scalars().all() if message_id}


async def ballots_for_resolution(
    release_key: str,
    vote_seq: int,
    caller_data: db.Session | None = None,
) -> list[sql.BallotPaper]:
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        row_number = sqlalchemy.func.row_number().over(
            partition_by=(via(sql.BallotPaper.vote_round), via(sql.BallotPaper.voter_asf_uid)),
            order_by=via(sql.BallotPaper.id).desc(),
        )
        latest_ids = (
            sqlmodel.select(via(sql.BallotPaper.id).label("ballot_id"), row_number.label("row_number"))
            .where(sql.BallotPaper.release_key == release_key)
            .where(sql.BallotPaper.vote_seq == vote_seq)
            .where(sql.BallotPaper.vote_mode == sql.VoteMode.TRUSTED)
            .subquery()
        )
        query = (
            sqlmodel.select(sql.BallotPaper)
            .join(latest_ids, via(sql.BallotPaper.id) == latest_ids.c.ballot_id)
            .where(latest_ids.c.row_number == 1)
            .order_by(via(sql.BallotPaper.vote_round).asc(), via(sql.BallotPaper.voter_asf_uid).asc())
        )
        result = await data.execute(query)
        return list(result.scalars().all())


async def candidate_drafts(project: sql.Project) -> list[sql.Release]:
    """Get the candidate drafts for the project."""
    return await releases_by_phase(project, sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)


async def candidates(project: sql.Project) -> list[sql.Release]:
    """Get the candidate releases for the project."""
    return await releases_by_phase(project, sql.ReleasePhase.RELEASE_CANDIDATE)


async def check_results_for_revision(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision_number: safe.RevisionNumber,
    *,
    checker: str | None = None,
    include_legacy_revision_results: bool = False,
    member: bool | None = None,
    rel_path: str | None = None,
    statuses: Sequence[sql.CheckResultStatus] | None = None,
    caller_data: db.Session | None = None,
) -> list[sql.CheckResult]:
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = await _check_results_query(
            data, project_key, version_key, revision_number, checker, include_legacy_revision_results, rel_path
        )
        if query is None:
            return []
        if member is not None:
            member_rel_path = via(sql.CheckResult.member_rel_path)
            query = query.where(member_rel_path.is_not(None) if member else member_rel_path.is_(None))
        if statuses is not None:
            query = query.where(via(sql.CheckResult.status).in_(statuses))
        return list(
            await query.order_by(
                sql.validate_instrumented_attribute(sql.CheckResult.checker).asc(),
                sql.validate_instrumented_attribute(sql.CheckResult.created).desc(),
                sql.validate_instrumented_attribute(sql.CheckResult.id).desc(),
            ).all()
        )


async def checks_for(
    release: sql.Release,
    revision: safe.RevisionNumber | None = None,
    rel_path: str | None = None,
    member: bool | None = None,
    statuses: Sequence[sql.CheckResultStatus] | None = None,
    caller_data: db.Session | None = None,
) -> list[sql.CheckResult]:
    """Get the check results for a release, optionally for a specific revision and/or file path."""
    if revision is None:
        revision = release.safe_latest_revision_number
    return await check_results_for_revision(
        release.safe_project_key,
        release.safe_version_key,
        revision,
        member=member,
        rel_path=rel_path,
        statuses=statuses,
        caller_data=caller_data,
    )


async def checks_tally_for(
    release: sql.Release,
    revision: safe.RevisionNumber | None = None,
    *,
    statuses: Sequence[sql.CheckResultStatus],
    caller_data: db.Session | None = None,
) -> ChecksTally:
    if revision is None:
        revision = release.safe_latest_revision_number
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = await _check_results_query(
            data, release.safe_project_key, release.safe_version_key, revision, None, False, None
        )
        if query is None:
            return ChecksTally([], [])
        rows = query.query.subquery()
        member = rows.c.member_rel_path.is_not(None).label("member")
        counted = await data.execute(
            sqlalchemy.select(
                rows.c.primary_rel_path, rows.c.checker, rows.c.status, member, sqlalchemy.func.count()
            ).group_by(rows.c.primary_rel_path, rows.c.checker, rows.c.status, member)
        )
        counts = [
            CheckCount(path, checker, sql.CheckResultStatus(status), bool(flag), total)
            for path, checker, status, flag, total in counted.all()
        ]
        results = await (
            query.where(via(sql.CheckResult.status).in_(statuses))
            .order_by(
                via(sql.CheckResult.checker).asc(),
                via(sql.CheckResult.created).desc(),
                via(sql.CheckResult.id).desc(),
            )
            .all()
        )
    return ChecksTally(counts, list(results))


async def ci_builds_enabled(committee_key: str | None, caller_data: db.Session | None = None) -> bool:
    """Whether GitHub Actions workflows can upload to the committee's projects."""
    if committee_key is None:
        return False
    if committee_key in CI_BUILDS_TEST_COMMITTEES:
        return True
    async with db.ensure_session(caller_data) as data:
        committee = await data.committee(key=committee_key).get()
    if (committee is None) or (not committee.github_oidc_enabled):
        return False
    # The setting has no effect without a key, so a committee that loses its key stops uploading
    return await automated_release_signing_key_held(committee_key, caller_data)


async def committee_dev_lists(committee: sql.Committee, caller_data: db.Session | None = None) -> list[str]:
    """The committee's dev lists, which votes can go to."""
    async with db.ensure_session(caller_data) as data:
        rows = await data.mailing_list(domain=committee.list_domain).all()
    labels = sorted(row.label for row in rows if (row.label == "dev") or row.label.endswith("-dev"))
    # Plain dev goes first, as most committees have one
    labels.sort(key=lambda label: label != "dev")
    return [f"{label}@{committee.list_domain}" for label in labels]


async def committee_has_used_atr(data: db.Session, committee_key: str) -> bool:
    """Whether any project of the committee has a release in progress, a vote started in ATR,
    or an artifact that ATR published."""
    via = sql.validate_instrumented_attribute
    projects = sqlmodel.select(via(sql.Project.key)).where(via(sql.Project.committee_key) == committee_key)
    worked = (
        sqlmodel.select(via(sql.Release.key))
        .where(
            via(sql.Release.project_key).in_(projects),
            sqlmodel.or_(
                via(sql.Release.phase) != sql.ReleasePhase.RELEASE,
                via(sql.Release.vote_started).is_not(None),
            ),
        )
        .limit(1)
    )
    published = (
        sqlmodel.select(via(sql.Artifact.project_key))
        .where(via(sql.Artifact.project_key).in_(projects), via(sql.Artifact.managed).is_(True))
        .limit(1)
    )
    if (await data.execute(worked)).first() is not None:
        return True
    return (await data.execute(published)).first() is not None


async def compose_project_for_payload(
    payload: github.TrustedPublisherPayload,
    asf_uid: str | None,
    project_key: safe.ProjectKey | None,
) -> tuple[str, sql.Project]:
    """Find the project a verified GitHub workflow token may upload to, or refuse with a 4xx error."""
    if asf_uid is None:
        raise errors.ASFQuartException("Uploads need a GitHub account linked to an ASF user", errorcode=403)
    # GitHub keeps the original actor on a re-run and the token doesn't say who re-ran it
    if payload.run_attempt != "1":
        raise errors.ASFQuartException(
            f"This is attempt {payload.run_attempt} of workflow run {payload.run_id}, and ATR only accepts "
            "the first attempt of a run. Start a new run of the workflow instead of re-running this one.",
            errorcode=403,
        )
    if project_key is None:
        project = await _compose_project_from_workflow(payload)
        await _upload_restrictions_check(project, payload)
        return asf_uid, project

    async with db.session() as data:
        project = await data.project(key=str(project_key), _committee=True).get()
        if project is None:
            raise errors.ASFQuartException(f"Project '{project_key}' not found", errorcode=404)
        if not project.is_active:
            raise errors.ASFQuartException(
                f"Project '{project_key}' is archived, so it cannot take uploads", errorcode=403
            )
        committee = project.committee
        if committee is None:
            raise errors.ASFQuartException(f"Project '{project_key}' has no committee", errorcode=409)
        if not await ci_builds_enabled(committee.key, data):
            raise errors.ASFQuartException(_ci_builds_refusal(committee), errorcode=403)
    if payload.repository.lower() not in project.upload_repositories:
        raise errors.ASFQuartException(
            f"Repository {payload.repository} is not in the repository list of project '{project_key}'. "
            f"A {committee.key} PMC member or release manager can add it at "
            f"{util.absolute_url(f'/projects/{project_key}')}",
            errorcode=403,
        )
    await _upload_restrictions_check(project, payload)
    return asf_uid, project


def committee_vote_mode_action(committee: sql.Committee) -> sql.ApprovalAction:
    if committee.effective_vote_mode == sql.VoteMode.EMAIL:
        return sql.ApprovalAction.EMAIL_VOTING
    if committee.effective_automatic_vote_resolution:
        return sql.ApprovalAction.TRUSTED_VOTING
    return sql.ApprovalAction.TRUSTED_VOTING_MANUAL_RESOLUTION


async def committee_vote_mode_request_error(committee: sql.Committee, data: db.Session) -> str | None:
    if util.committee_is_standing(committee.key):
        return "Streamlined voting isn't available for this committee, because it doesn't make releases."
    if committee.is_podling and (committee.effective_vote_mode == sql.VoteMode.EMAIL):
        return "Streamlined voting can't be turned on for a podling."
    pending = await data.approval_request(
        committee_key=committee.key,
        project_key=None,
        status_in=[sql.ApprovalStatus.PENDING, sql.ApprovalStatus.APPROVED],
    ).get()
    if pending is None:
        return None
    closes = pending.closes_at.strftime("%Y-%m-%d %H:%M UTC")
    return f"The CAP vote to {util.cap_vote_mode_change(pending.action)} closes {closes}."


def committee_vote_mode_targets(committee: sql.Committee) -> list[sql.ApprovalAction]:
    current = committee_vote_mode_action(committee)
    targets = [sql.ApprovalAction.EMAIL_VOTING]
    if not committee.is_podling:
        targets += [sql.ApprovalAction.TRUSTED_VOTING_MANUAL_RESOLUTION, sql.ApprovalAction.TRUSTED_VOTING]
    return [target for target in targets if (target != current)]


async def count_checks_for_revision_by_status(
    status: sql.CheckResultStatus,
    release: sql.Release,
    revision_number: safe.RevisionNumber,
    caller_data: db.Session | None = None,
):
    file_path_checks = await attestable.load_checks(release.safe_project_key, release.safe_version_key, revision_number)
    check_hashes = [h for inner in file_path_checks.values() for h in inner.values()]
    if len(check_hashes) == 0:
        return 0
    async with db.ensure_session(caller_data) as data:
        via = sql.validate_instrumented_attribute
        query = (
            sqlmodel.select(sqlalchemy.func.count())
            .select_from(sql.CheckResult)
            .where(
                via(sql.CheckResult.inputs_hash).in_(check_hashes),
                sql.CheckResult.status == status,
            )
        )
        result = await data.execute(query)
        return result.scalar_one()


async def cycle_overrides_unmatched(
    project_key: str, caller_data: db.Session | None = None
) -> list[sql.CycleOverrides]:
    """The cycle overrides of a project that apply to nothing, as no release is in their cycle."""
    async with db.ensure_session(caller_data) as data:
        all_overrides = await data.cycle_overrides(project_key=project_key).all()
        if not all_overrides:
            return []
        releases = await data.release(project_key=project_key, _project=False, _committee=False).all()
    in_use = {cycles.release_cycle(release) for release in releases}
    return [overrides for overrides in all_overrides if overrides.cycle not in in_use]


async def has_blocker_checks(
    release: sql.Release, revision_number: safe.RevisionNumber, caller_data: db.Session | None = None
) -> bool:
    count = await count_checks_for_revision_by_status(
        sql.CheckResultStatus.BLOCKER, release, revision_number, caller_data
    )
    return count > 0


async def latest_ballot_for_voter(
    release_key: str,
    vote_seq: int,
    voter_asf_uid: str,
    caller_data: db.Session | None = None,
    *,
    vote_mode: sql.VoteMode,
) -> sql.BallotPaper | None:
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.BallotPaper)
            .where(sql.BallotPaper.release_key == release_key)
            .where(sql.BallotPaper.vote_seq == vote_seq)
            .where(sql.BallotPaper.voter_asf_uid == voter_asf_uid)
            .where(sql.BallotPaper.vote_mode == vote_mode)
            .order_by(via(sql.BallotPaper.id).desc())
            .limit(1)
        )
        return (await data.execute(query)).scalar_one_or_none()


async def first_release_guidance(project_key: str, asf_uid: str) -> Literal["project", "user"] | None:
    """Whose first release through ATR this would be, if anyone's.

    A project that has never published through ATR comes first, since its settings are the ones
    that can't be put right afterwards.
    """
    via = sql.validate_instrumented_attribute
    published = (
        sqlmodel.select(via(sql.Artifact.project_key))
        .where(via(sql.Artifact.project_key) == project_key, via(sql.Artifact.managed).is_(True))
        .limit(1)
    )
    worked = sqlmodel.select(via(sql.Revision.asfuid)).where(via(sql.Revision.asfuid) == asf_uid).limit(1)
    async with db.session() as data:
        if (await data.execute(published)).first() is None:
            return "project"
        if (await data.execute(worked)).first() is None:
            return "user"
    return None


async def gate_unvoted_projects(data: db.Session, repository: str, workflow: str, run_id: int) -> list[str]:
    projects = await _trusted_project_upload_matches(data, workflow, repository)
    return sorted(
        [project.key for project in projects if not await _gate_run_voted(data, project.key, repository, run_id)]
    )


async def latest_catalogued_directory(project_key: str, excluding_version: str) -> tuple[str, str] | None:
    """The version and dist directory of the project's most recently dated catalogued artifact,
    leaving out the version being released."""
    via = sql.validate_instrumented_attribute
    query = (
        sqlmodel.select(via(sql.Artifact.version), via(sql.Artifact.download_path_suffix))
        .where(
            via(sql.Artifact.project_key) == project_key,
            via(sql.Artifact.version) != excluding_version,
            via(sql.Artifact.download_path_suffix).is_not(None),
            via(sql.Artifact.download_path_suffix) != "",
            db.catalogued_artifact(),
        )
        .order_by(via(sql.Artifact.dated).desc().nulls_last())
        .limit(1)
    )
    async with db.session() as data:
        row = (await data.execute(query)).first()
    if row is None:
        return None
    return row[0], row[1]


async def latest_info(
    project_key: safe.ProjectKey, version_key: safe.VersionKey
) -> tuple[safe.RevisionNumber, str, datetime.datetime] | None:
    """Get the name, editor, and timestamp of the latest revision."""
    async with db.session() as data:
        # TODO: No need to get release here
        # Just use maximum seq from revisions
        release = await data.release(project_key=str(project_key), version=str(version_key), _project=True).demand(
            RuntimeError(f"Release {project_key} {version_key} does not exist")
        )
        if release.latest_revision_number is None:
            return None
        revision = await data.revision(release_key=release.key, number=release.latest_revision_number).get()
        if not revision:
            return None
    return revision.safe_number, revision.asfuid, revision.created


async def latest_revision(release: sql.Release, caller_data: db.Session | None = None) -> sql.Revision | None:
    if release.latest_revision_number is None:
        return None
    async with db.ensure_session(caller_data) as data:
        return await data.revision(release_key=release.key, number=release.latest_revision_number).get()


async def member_note_count(
    release: sql.Release,
    rel_path: str,
    revision: safe.RevisionNumber | None = None,
    caller_data: db.Session | None = None,
) -> int:
    if revision is None:
        revision = release.safe_latest_revision_number
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = await _check_results_query(
            data,
            release.safe_project_key,
            release.safe_version_key,
            revision,
            None,
            False,
            rel_path,
        )
        if query is None:
            return 0
        notes = query.where(
            via(sql.CheckResult.member_rel_path).is_not(None),
            via(sql.CheckResult.status) == sql.CheckResultStatus.NOTE,
        )
        result = await data.execute(sqlalchemy.select(sqlalchemy.func.count()).select_from(notes.query.subquery()))
        return result.scalar_one()


async def message_send_task(
    project_key: str, version_key: str, message_id: str, caller_data: db.Session | None = None
) -> sql.Task | None:
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.Task)
            .where(sql.Task.project_key == project_key)
            .where(sql.Task.version_key == version_key)
            .where(sql.Task.task_type == sql.TaskType.MESSAGE_SEND)
            .where(sqlalchemy.func.json_extract(via(sql.Task.task_args), "$.message_id") == message_id)
            .limit(1)
        )
        return (await data.execute(query)).scalar_one_or_none()


async def pending_quarantine_count(release_key: str, caller_data: db.Session | None = None) -> int:
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sqlalchemy.func.count())
            .select_from(sql.Quarantined)
            .where(sql.Quarantined.release_key == release_key)
            .where(via(sql.Quarantined.status).in_([sql.QuarantineStatus.STAGING, sql.QuarantineStatus.PENDING]))
        )
        return (await data.execute(query)).scalar_one()


async def previews(project: sql.Project) -> list[sql.Release]:
    """Get the preview releases for the project."""
    return await releases_by_phase(project, sql.ReleasePhase.RELEASE_PREVIEW)


async def previous_release_was_managed(
    data: db.Session, project_key: str, version: str, released: datetime.datetime
) -> bool:
    """Whether the project's last release before this one was published by ATR."""
    via = sql.validate_instrumented_attribute
    previous = (
        sqlmodel.select(via(sql.Release.version))
        .where(
            via(sql.Release.project_key) == project_key,
            via(sql.Release.phase) == sql.ReleasePhase.RELEASE,
            via(sql.Release.version) != version,
            via(sql.Release.released).is_not(None),
            via(sql.Release.released) <= released,
        )
        .order_by(via(sql.Release.released).desc())
        .limit(1)
    )
    previous_version = (await data.execute(previous)).scalar_one_or_none()
    if previous_version is None:
        return False
    managed = await data.artifact(project_key=project_key, version=previous_version, managed=True).limit(1).get()
    return managed is not None


async def prior_release_for_archive(
    project: sql.Project, version: str, caller_data: db.Session | None = None
) -> sql.Release | None:
    """Find the prior release in the same cycle still eligible for archival."""
    via = sql.validate_instrumented_attribute
    query = (
        sqlmodel.select(sql.Release)
        .where(
            sql.Release.project_key == project.key,
            sql.Release.phase == sql.ReleasePhase.RELEASE,
            via(sql.Release.is_archived).is_(False),
        )
        .where(via(sql.Release.version) != version)
    )
    async with db.ensure_session(caller_data) as data:
        result = await data.execute(query)
        candidates = list(result.scalars().all())
    return cycles.prior_release_in_cycle(project, version, candidates)


def project_action_eligibility_error(
    project: sql.Project,
    action: sql.ApprovalAction,
    active_sibling_count: int,
    *,
    completing: bool = False,
    requested_at: datetime.datetime | None = None,
) -> str | None:
    # Unarchival brings back a project the PMC archived, and adds to the committee's active
    # projects rather than taking one away, so the archive and delete checks don't apply
    if action == sql.ApprovalAction.UNARCHIVE:
        return _unarchive_eligibility_error(project)
    return _archive_or_delete_eligibility_error(
        project, action, active_sibling_count, completing=completing, requested_at=requested_at
    )


async def project_latest_finished(data: db.Session) -> dict[str, tuple[int, str, datetime.datetime | None]]:
    via = sql.validate_instrumented_attribute
    latest = sqlalchemy.func.coalesce(via(sql.Release.released), via(sql.Release.created))
    row_number = sqlalchemy.func.row_number().over(
        partition_by=via(sql.Release.project_key), order_by=(latest.desc(), via(sql.Release.key).desc())
    )
    count = sqlalchemy.func.count().over(partition_by=via(sql.Release.project_key))
    ranked = (
        sqlalchemy.select(
            via(sql.Release.project_key),
            via(sql.Release.version),
            via(sql.Release.released),
            row_number.label("row_number"),
            count.label("count"),
        )
        .where(via(sql.Release.phase) == sql.ReleasePhase.RELEASE)
        .subquery()
    )
    query = sqlalchemy.select(ranked.c.project_key, ranked.c.version, ranked.c.released, ranked.c.count).where(
        ranked.c.row_number == 1
    )
    result = await data.execute(query)
    return {project_key: (count, version, released) for project_key, version, released, count in result.all()}


async def project_latest_releases(
    data: db.Session, project_keys: Sequence[str] | None = None
) -> dict[str, datetime.datetime]:
    """Map project key to the released date of its most recent finished release."""
    via = sql.validate_instrumented_attribute
    query = (
        sqlmodel.select(sql.Release.project_key, sqlalchemy.func.max(via(sql.Release.released)))
        .where(sql.Release.phase == sql.ReleasePhase.RELEASE)
        .group_by(via(sql.Release.project_key))
    )
    if project_keys is not None:
        query = query.where(via(sql.Release.project_key).in_(project_keys))
    result = await data.execute(query)
    return {key: released for key, released in result.all() if released is not None}


def project_order_key(project: sql.Project, latest_release: datetime.datetime | None) -> tuple[bool, float, str]:
    """Order committee projects with the main project first, then by most recent release."""
    # A project keyed after its committee is the main one; umbrella committees have none
    # TODO: This could use a lack of "super_project_id" but we'd need a rule to encode these from history
    is_main = (project.committee_key is not None) and (str(project.key) == str(project.committee_key))
    # Negated so that recent releases sort first, with never-released projects last
    recency = -latest_release.timestamp() if latest_release else float("inf")
    return (not is_main, recency, project.display_name.lower())


async def project_ready_for_approval(
    project_key: safe.ProjectKey, action: sql.ApprovalAction, data: db.Session
) -> tuple[sql.Project, sql.Committee] | str:
    """Return the project and its committee if an approval vote may be started, or the reason it may not."""
    project = await data.project(key=str(project_key), _committee=True, _releases=True).get()
    if (project is None) or (project.committee is None):
        return f"Project '{project_key}' not found."
    if project.committee.is_podling:
        return (
            "CAP approval voting is not available for podlings. Archival or deletion of a podling is an"
            " Incubator PMC decision."
        )
    active_siblings = len(
        await data.project(committee_key=project.committee.key, status=sql.ProjectStatus.ACTIVE, _committee=False).all()
    )
    eligibility_error = project_action_eligibility_error(project, action, active_siblings)
    if eligibility_error is not None:
        return eligibility_error
    existing = await data.approval_request(
        project_key=str(project_key),
        status_in=[sql.ApprovalStatus.PENDING, sql.ApprovalStatus.APPROVED],
    ).get()
    if existing is not None:
        return f"A CAP approval request to {existing.action.value} this project is already in progress."
    return project, project.committee


async def project_release_counts(data: db.Session) -> dict[str, tuple[int, int]]:
    via = sql.validate_instrumented_attribute
    active_case = sqlalchemy.case(
        (
            sqlalchemy.and_(
                via(sql.Release.phase) != sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
                via(sql.Release.is_archived).is_(False),
            ),
            1,
        ),
        else_=0,
    )
    query = sqlmodel.select(
        sql.Release.project_key, sqlalchemy.func.count(), sqlalchemy.func.sum(active_case)
    ).group_by(via(sql.Release.project_key))
    result = await data.execute(query)
    return {key: (total, active) for key, total, active in result.all()}


async def published_ballots(data: db.Session, releases: Sequence[sql.Release]) -> dict[str, list[sql.BallotPaper]]:
    """Each voter's last ballot in the streamlined vote each release passed, by release key."""
    vote_seqs = {release.key: release.current_vote_seq for release in releases}
    if not vote_seqs:
        return {}
    via = sql.validate_instrumented_attribute
    query = (
        sqlmodel.select(sql.BallotPaper)
        .where(via(sql.BallotPaper.release_key).in_(list(vote_seqs)))
        .where(sql.BallotPaper.vote_mode == sql.VoteMode.TRUSTED)
        .order_by(via(sql.BallotPaper.id))
    )
    last: dict[str, dict[str, sql.BallotPaper]] = {key: {} for key in vote_seqs}
    for ballot in (await data.execute(query)).scalars().all():
        if ballot.vote_seq == vote_seqs[ballot.release_key]:
            last[ballot.release_key][ballot.voter_asf_uid] = ballot
    return {key: sorted(by_voter.values(), key=lambda ballot: ballot.created) for key, by_voter in last.items()}


async def recipients_problem(
    list_domain: str,
    action: sql.RecipientAction,
    addresses: Sequence[str],
    caller_data: db.Session | None = None,
) -> str | None:
    """Why these can't be a project's or cycle's recipients for an action, if so."""
    addresses = [address.strip().lower() for address in addresses if address and address.strip()]
    try:
        match action:
            case sql.RecipientAction.VOTE | sql.RecipientAction.VOTE_RESULT:
                validation.validate_vote_recipients(list_domain, addresses)
            case sql.RecipientAction.ANNOUNCE:
                validation.validate_announce_recipients(addresses)
    except ValueError as e:
        return str(e)
    async with db.ensure_session(caller_data) as data:
        # Before the first metadata update there are no lists to check against
        if not await data.mailing_list().limit(1).all():
            return None
        # With no lists known for the committee's domain, there's nothing to check its addresses against
        own_unknown = not await data.mailing_list(domain=list_domain).limit(1).all()
        for address in addresses:
            label, _, domain = address.rpartition("@")
            # lists.apache.org doesn't report private lists
            if (domain == list_domain) and (own_unknown or (label == "private")):
                continue
            if await data.mailing_list(domain=domain, label=label).get() is None:
                return (
                    f"{address} is not a mailing list at lists.apache.org."
                    " ATR can only detect a list which has received mail."
                )
    return None


async def release_completed_svn_publish_task(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    caller_data: db.Session | None = None,
) -> sql.Task | None:
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.Task)
            .where(sql.Task.project_key == str(project_key))
            .where(sql.Task.version_key == str(version_key))
            .where(sql.Task.task_type == sql.TaskType.SVN_PUBLISH)
            .where(sql.Task.status == sql.TaskStatus.COMPLETED)
            .order_by(via(sql.Task.added).desc())
        )
        for task in (await data.execute(query)).scalars().all():
            if _svn_publish_result(task) is not None:
                return task
        return None


async def release_completed_svn_publish_task_for_revision(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision_number: safe.RevisionNumber,
    caller_data: db.Session | None = None,
) -> sql.Task | None:
    """Return the most recently completed usable SVN_PUBLISH task for the revision."""
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.Task)
            .where(sql.Task.project_key == str(project_key))
            .where(sql.Task.version_key == str(version_key))
            .where(sql.Task.revision_number == str(revision_number))
            .where(sql.Task.task_type == sql.TaskType.SVN_PUBLISH)
            .where(sql.Task.status == sql.TaskStatus.COMPLETED)
            .order_by(via(sql.Task.added).desc())
        )
        for task in (await data.execute(query)).scalars().all():
            if _svn_publish_result(task) is not None:
                return task
        return None


async def release_current_vote_task(release: sql.Release, caller_data: db.Session | None = None) -> sql.Task | None:
    current_vote_seq = getattr(release, "current_vote_seq", None)
    if current_vote_seq is None:
        return await release_latest_vote_task(release, caller_data)
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.Task)
            .where(sql.Task.project_key == release.project_key)
            .where(sql.Task.version_key == release.version)
            .where(sql.Task.task_type == sql.TaskType.VOTE_INITIATE)
            .where(sqlalchemy.func.json_extract(sql.Task.task_args, "$.vote_seq") == current_vote_seq)
            .order_by(via(sql.Task.added).desc())
            .limit(1)
        )
        task = (await data.execute(query)).scalar_one_or_none()
        return task


async def release_cycle_overrides_recipients(
    release: sql.Release, action: sql.RecipientAction, caller_data: db.Session | None = None
) -> bool:
    """Whether the cycle a release is in has recipients of its own for an action."""
    async with db.ensure_session(caller_data) as data:
        overrides = await data.cycle_overrides(
            project_key=release.project_key, cycle=cycles.release_cycle(release)
        ).get()
    return (overrides is not None) and (action.value in (overrides.settings.get("recipient_defaults") or {}))


async def release_distribution_checks_held(release: sql.Release, caller_data: db.Session | None = None) -> bool:
    """Whether looking for the release's distributions would reveal an embargoed version."""
    if not release.is_embargoed:
        return False
    # Publishing to SVN dist makes the files public, so there's nothing left to reveal after that
    published = await release_completed_svn_publish_task(
        release.safe_project_key, release.safe_version_key, caller_data
    )
    return published is None


async def release_distribution_count_for_vote(release: sql.Release, caller_data: db.Session | None = None) -> int:
    """The number of distributions voters can look at, which leaves out the release only ones."""
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sqlalchemy.func.count())
            .select_from(sql.Distribution)
            .where(
                sql.Distribution.release_key == release.key,
                sql.Distribution.status != sql.DistributionStatus.DECLARED,
            )
        )
        result = await data.execute(query)
        return result.scalar_one()


async def release_early_second_round_task(
    release: sql.Release, caller_data: db.Session | None = None
) -> sql.Task | None:
    if release.current_vote_seq is None:
        return None
    via = sql.validate_instrumented_attribute
    current_vote_unchanged = (
        sqlmodel.select(sql.Release.key)
        .where(sql.Release.key == release.key, sql.Release.current_vote_seq == release.current_vote_seq)
        .exists()
    )
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.Task)
            .where(sql.Task.project_key == release.project_key)
            .where(sql.Task.version_key == release.version)
            .where(sql.Task.task_type == sql.TaskType.VOTE_INITIATE)
            .where(via(sql.Task.status).not_in([sql.TaskStatus.FAILED, sql.TaskStatus.BROKEN]))
            .where(sqlalchemy.func.json_extract(sql.Task.task_args, "$.vote_seq") > release.current_vote_seq)
            .where(current_vote_unchanged)
            .order_by(via(sql.Task.added).desc())
            .limit(1)
        )
        return (await data.execute(query)).scalar_one_or_none()


async def release_in_flight_svn_publish_task(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision_number: safe.RevisionNumber,
    caller_data: db.Session | None = None,
) -> sql.Task | None:
    """Return the most recent queued or active SVN_PUBLISH task."""
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.Task)
            .where(sql.Task.project_key == str(project_key))
            .where(sql.Task.version_key == str(version_key))
            .where(sql.Task.revision_number == str(revision_number))
            .where(sql.Task.task_type == sql.TaskType.SVN_PUBLISH)
            .where(via(sql.Task.status).in_([sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE]))
            .order_by(via(sql.Task.added).desc())
            .limit(1)
        )
        return (await data.execute(query)).scalar_one_or_none()


async def release_latest_failed_svn_publish_task(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision_number: safe.RevisionNumber,
    caller_data: db.Session | None = None,
) -> sql.Task | None:
    """Return the most recently failed SVN_PUBLISH task."""
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.Task)
            .where(sql.Task.project_key == str(project_key))
            .where(sql.Task.version_key == str(version_key))
            .where(sql.Task.revision_number == str(revision_number))
            .where(sql.Task.task_type == sql.TaskType.SVN_PUBLISH)
            .where(sql.Task.status == sql.TaskStatus.FAILED)
            .order_by(via(sql.Task.added).desc())
            .limit(1)
        )
        return (await data.execute(query)).scalar_one_or_none()


async def release_latest_vote_task(release: sql.Release, caller_data: db.Session | None = None) -> sql.Task | None:
    """Find the most recent VOTE_INITIATE task for this release."""
    via = sql.validate_instrumented_attribute
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sql.Task)
            .where(sql.Task.project_key == release.project_key)
            .where(sql.Task.version_key == release.version)
            .where(sql.Task.task_type == sql.TaskType.VOTE_INITIATE)
            .order_by(via(sql.Task.added).desc())
            .limit(1)
        )
        task = (await data.execute(query)).scalar_one_or_none()
        return task


async def release_queued_announcement(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    caller_data: db.Session | None = None,
) -> sql.Task | None:
    """The announcement waiting to be sent for the release, if one has been queued."""
    async with db.ensure_session(caller_data) as data:
        return await data.task(
            task_type=sql.TaskType.ANNOUNCE_WHEN_READY,
            status_in=[sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE],
            project_key=str(project_key),
            version_key=str(version_key),
        ).get()


async def release_ready_to_start_vote(
    session: web.Committer,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    data: db.Session,
) -> tuple[sql.Release, sql.Committee] | str:
    release = await session.release(
        project_key,
        version_key,
        data=data,
        with_project=True,
        with_committee=True,
        with_project_release_policy=True,
    )

    latest_revision_number = release.latest_revision_number
    if latest_revision_number is None:
        return "No revision found for this release"

    committee = release.committee
    if committee is None:
        return "The committee for this release was not found"

    if release.expedited and committee.is_podling:
        return "Expedited releases are not available for podling projects"

    if await has_blocker_checks(release, release.safe_latest_revision_number, caller_data=data):
        return "This release candidate draft has blockers. Please fix the blockers before starting a vote."

    if await pending_quarantine_count(release.key, caller_data=data) > 0:
        return PENDING_QUARANTINE_VOTE_BLOCK_MESSAGE

    authorisation = await principal.Authorisation(session)
    is_release_manager = (not release.expedited) and user.is_release_manager(committee, session.uid)
    # This mirrors the storage release manager role so the vote pages can show or hide the start option
    if not (authorisation.is_member_of(committee.key) or is_release_manager):
        return "You must be a PMC member or designated release manager of this project to start a vote"

    has_files = await util.has_files(release)
    if not has_files:
        return "This release candidate draft has no files yet. Please add some files before starting a vote."

    return release, committee


async def release_revision_voted_on(
    release: sql.Release, revision_number: safe.RevisionNumber, caller_data: db.Session | None = None
) -> bool:
    if release.voted_revision_number == str(revision_number):
        return True
    async with db.ensure_session(caller_data) as data:
        query = (
            sqlmodel.select(sqlalchemy.func.count())
            .select_from(sql.Task)
            .where(sql.Task.project_key == release.project_key)
            .where(sql.Task.version_key == release.version)
            .where(sql.Task.task_type == sql.TaskType.VOTE_INITIATE)
            .where(sqlalchemy.func.json_extract(sql.Task.task_args, "$.revision_number") == str(revision_number))
        )
        return (await data.execute(query)).scalar_one() > 0


async def release_settings(release: sql.Release, caller_data: db.Session | None = None) -> cycles.ReleaseSettings:
    """The settings a release uses: its project's, with any overrides for the release's cycle in place."""
    return await _cycle_settings(release.project_key, cycles.release_cycle(release), caller_data)


async def releases_by_phase(project: sql.Project, phase: sql.ReleasePhase) -> list[sql.Release]:
    """Get the releases for the project by phase."""

    query = (
        sqlmodel.select(sql.Release)
        .where(
            sql.Release.project_key == project.key,
            sql.Release.phase == phase,
        )
        .order_by(sql.validate_instrumented_attribute(sql.Release.created).desc())
    )

    results = []
    async with db.session() as data:
        for result in (await data.execute(query)).all():
            release = result[0]
            results.append(release)

    for release in results:
        # The caller already has the project, so stitch it on as loaded state rather than eager loading
        db.set_committed_value(release, "project", project)
    return results


async def releases_in_progress(project: sql.Project) -> list[sql.Release]:
    """Get the releases in progress for the project."""
    drafts = await candidate_drafts(project)
    cands = await candidates(project)
    prevs = await previews(project)
    return drafts + cands + prevs


async def project_bytes_in_progress(data: db.Session, project_key: str) -> int:
    """Return the size of the distinct content held by the project's releases in progress."""
    content = _content_in_progress()
    query = sqlmodel.select(sqlalchemy.func.coalesce(sqlalchemy.func.sum(content.c.size), 0)).where(
        content.c.project_key == project_key
    )
    return (await data.execute(query)).scalar_one()


async def project_bytes_in_progress_by_project(data: db.Session) -> dict[str, int]:
    content = _content_in_progress()
    query = sqlmodel.select(content.c.project_key, sqlalchemy.func.coalesce(sqlalchemy.func.sum(content.c.size), 0))
    return {project_key: held for project_key, held in (await data.execute(query.group_by(content.c.project_key)))}


async def release_content_hashes(data: db.Session, release_key: str) -> set[str]:
    """Return the hash of every file that any revision of the release has held."""
    via = sql.validate_instrumented_attribute
    query = (
        sqlmodel.select(sql.ReleaseFileState.content_hash)
        .where(via(sql.ReleaseFileState.release_key) == release_key, via(sql.ReleaseFileState.present).is_(True))
        .distinct()
    )
    return {content_hash for content_hash in (await data.execute(query)).scalars() if content_hash is not None}


async def release_sizes_in_progress(data: db.Session) -> list[tuple[str, int, int]]:
    """Return the project, size and file count of the latest revision of each release in progress."""
    via = sql.validate_instrumented_attribute
    latest = (
        sqlmodel.select(
            via(sql.ReleaseFileState.release_key).label("release_key"),
            via(sql.ReleaseFileState.present).label("present"),
            via(sql.ReleaseFileState.size).label("size"),
            sqlalchemy.func.row_number()
            .over(
                partition_by=(via(sql.ReleaseFileState.release_key), via(sql.ReleaseFileState.path)),
                order_by=via(sql.ReleaseFileState.since_revision_seq).desc(),
            )
            .label("recency"),
        )
    ).subquery()
    query = (
        sqlmodel.select(
            via(sql.Release.project_key),
            sqlalchemy.func.coalesce(sqlalchemy.func.sum(latest.c.size), 0),
            sqlalchemy.func.count(),
        )
        .join(latest, via(sql.Release.key) == latest.c.release_key)
        .where(
            via(sql.Release.phase) != sql.ReleasePhase.RELEASE,
            latest.c.recency == 1,
            latest.c.present.is_(True),
        )
        .group_by(via(sql.Release.key))
    )
    return [(project_key, size, files) for project_key, size, files in await data.execute(query)]


async def releases_in_progress_count(data: db.Session, project_key: str) -> int:
    via = sql.validate_instrumented_attribute
    query = (
        sqlmodel.select(sqlalchemy.func.count())
        .select_from(sql.Release)
        .where(via(sql.Release.project_key) == project_key, via(sql.Release.phase) != sql.ReleasePhase.RELEASE)
    )
    return (await data.execute(query)).scalar_one()


async def releases_in_progress_count_by_project(data: db.Session) -> dict[str, int]:
    via = sql.validate_instrumented_attribute
    query = (
        sqlmodel.select(via(sql.Release.project_key), sqlalchemy.func.count())
        .where(via(sql.Release.phase) != sql.ReleasePhase.RELEASE)
        .group_by(via(sql.Release.project_key))
    )
    return {project_key: count for project_key, count in await data.execute(query)}


async def releases_people(releases: Sequence[sql.Release]) -> dict[str, list[str]]:
    if not releases:
        return {}
    via = sql.validate_instrumented_attribute
    keys = [release.key for release in releases]
    revisions = (
        sqlmodel.select(via(sql.Release.key), via(sql.Revision.asfuid), via(sql.Revision.created))
        .join(sql.Revision, via(sql.Revision.release_key) == via(sql.Release.key))
        .where(via(sql.Release.key).in_(keys))
    )
    votes = (
        sqlmodel.select(via(sql.Release.key), via(sql.Task.asf_uid), via(sql.Task.added))
        .join(
            sql.Task,
            sqlalchemy.and_(
                via(sql.Task.project_key) == via(sql.Release.project_key),
                via(sql.Task.version_key) == via(sql.Release.version),
            ),
        )
        .where(via(sql.Release.key).in_(keys), via(sql.Task.task_type) == sql.TaskType.VOTE_INITIATE)
    )
    async with db.session() as data:
        rows = [*(await data.execute(revisions)).all(), *(await data.execute(votes)).all()]
    people: dict[str, list[str]] = {key: [] for key in keys}
    for key, uid, _when in sorted(rows, key=lambda row: row[2]):
        if uid and (uid != constants.SYSTEM_SERVICE_UID) and (uid not in people[key]):
            people[key].append(uid)
    return people


def task_mid_get(latest_vote_task: sql.Task) -> str | None:
    # if util.is_dev_environment():
    #     import atr.db.interaction as interaction

    #     return interaction.TEST_MID
    # # TODO: Improve this

    result = latest_vote_task.result
    if not isinstance(result, results.VoteInitiate):
        return None
    return result.mid


def task_recipient_get(latest_vote_task: sql.Task) -> str | None:
    result = latest_vote_task.result
    if not isinstance(result, results.VoteInitiate):
        return None
    if not result.email_to:
        return None
    return result.email_to


async def tasks_ongoing(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, revision_number: safe.RevisionNumber | None = None
) -> int:
    tasks = sqlmodel.select(sqlalchemy.func.count()).select_from(sql.Task)
    async with db.session() as data:
        query = tasks.where(
            sql.Task.project_key == str(project_key),
            sql.Task.version_key == str(version_key),
            sql.Task.revision_number
            == (sql.RELEASE_LATEST_REVISION_NUMBER if (revision_number is None) else str(revision_number)),
            sql.validate_instrumented_attribute(sql.Task.status).in_([sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE]),
        )
        result = await data.execute(query)
        return result.scalar_one()


async def tasks_ongoing_revision(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision_number: safe.RevisionNumber | None = None,
) -> tuple[int, str | None]:
    via = sql.validate_instrumented_attribute
    async with db.session() as session:
        release = await session.release(project_key=str(project_key), version=str(version_key)).get()
        if release is None:
            return 0, None
        subquery = (
            sqlalchemy.select(via(sql.Revision.number))
            .where(
                via(sql.Revision.release_key) == release.key,
            )
            .order_by(via(sql.Revision.seq).desc())
            .limit(1)
            .scalar_subquery()
            .label("latest_revision")
        )

        query = (
            sqlmodel.select(
                sqlalchemy.func.count().label("task_count"),
                subquery,
            )
            .select_from(sql.Task)
            .where(
                sql.Task.project_key == str(project_key),
                sql.Task.version_key == str(version_key),
                sql.Task.revision_number == (subquery if (revision_number is None) else str(revision_number)),
                sql.validate_instrumented_attribute(sql.Task.status).in_(
                    [sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE],
                ),
            )
        )
        task_count, latest_revision = (await session.execute(query)).one()
        return task_count, latest_revision


async def trusted_ballot_details(
    release: sql.Release,
    vote_seq: int,
    expected_vote_round: int | None,
    caller_data: db.Session | None = None,
) -> tuple[list[TrustedBallotDetail], TrustedVoteSummary]:
    if caller_data is None:
        ballots = await ballots_for_resolution(release.key, vote_seq)
    else:
        ballots = await ballots_for_resolution(release.key, vote_seq, caller_data)
    return await trusted_ballot_details_from_ballots(
        release,
        ballots,
        expected_vote_round,
        caller_data=caller_data,
    )


async def trusted_ballot_details_from_ballots(
    release: sql.Release,
    ballots: Sequence[sql.BallotPaper],
    expected_vote_round: int | None,
    caller_data: db.Session | None = None,
) -> tuple[list[TrustedBallotDetail], TrustedVoteSummary]:
    return await _trusted_ballot_details_from_ballots(
        release,
        ballots,
        expected_vote_round=expected_vote_round,
        caller_data=caller_data,
    )


async def trusted_ballot_summary(
    release: sql.Release,
    ballots: Sequence[sql.BallotPaper],
    caller_data: db.Session | None = None,
) -> TrustedVoteSummary:
    _details, summary = await _trusted_ballot_details_from_ballots(
        release,
        ballots,
        caller_data=caller_data,
    )
    return summary


async def trusted_jwt(
    publisher: str, jwt: str, phase: TrustedProjectPhase
) -> tuple[github.TrustedPublisherPayload, str, sql.Project]:
    payload, asf_uid = await validate_trusted_jwt(publisher, jwt)
    # JWT could be for an ASF user or the trusted role, but we need a user here.
    if asf_uid is None:
        raise InteractionError("ASF user not found")
    project = await _trusted_project(payload.repository, payload.workflow_ref, phase)
    return payload, asf_uid, project


async def trusted_jwt_for_dist(
    publisher: str,
    jwt: str,
    asf_uid: str,
    phase: TrustedProjectPhase,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> tuple[github.TrustedPublisherPayload, str, sql.Project, sql.Release]:
    payload, asf_uid_from_jwt = await validate_trusted_jwt(publisher, jwt)
    if asf_uid_from_jwt is not None:
        raise InteractionError("Must use Trusted Publishing when specifying ASF UID")
    project, release = await _trusted_dist_lookup(asf_uid, phase, project_key, version_key)
    return payload, asf_uid, project, release


async def trusted_project_for_payload(
    payload: github.TrustedPublisherPayload,
    asf_uid: str | None,
    phase: TrustedProjectPhase,
) -> tuple[str, sql.Project]:
    """Look up the project for an already-verified Trusted Publisher payload."""
    if asf_uid is None:
        raise InteractionError("ASF user not found")
    project = await _trusted_project(payload.repository, payload.workflow_ref, phase)
    return asf_uid, project


async def trusted_release_for_payload(
    payload_asf_uid: str | None,
    asserted_asf_uid: str,
    phase: TrustedProjectPhase,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> tuple[sql.Project, sql.Release]:
    """Look up project+release for an already-verified body_oidc workflow token."""
    if payload_asf_uid is not None:
        raise InteractionError("Must use Trusted Publishing when specifying ASF UID")
    return await _trusted_dist_lookup(asserted_asf_uid, phase, project_key, version_key)


def trusted_vote_round(release: sql.Release) -> int | None:
    if (release.committee is not None) and release.committee.is_podling:
        return 1 if (release.podling_thread_id is None) else 2
    return None


async def trusted_workflow_run(
    payload: github.TrustedPublisherPayload, task_id: int, project_key: safe.ProjectKey
) -> None:
    if payload.run_id is None:
        raise InteractionError("JWT has no workflow run ID")
    async with db.session() as data:
        await data.workflow_status(run_id=int(payload.run_id), task_id=task_id, project_key=str(project_key)).demand(
            InteractionError(f"Workflow run {payload.run_id} was not dispatched by ATR for task {task_id}")
        )


async def uploadable_draft(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, asf_uid: str, *, from_workflow: bool
) -> sql.Release | None:
    """The draft a caller could add to, or None. A workflow's credential is never shown an embargoed one."""
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).get()
    if (release is None) or ((not from_workflow) and user.embargo_denies(release, asf_uid, is_member=False)):
        return None
    if release.phase != sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT:
        return None
    if from_workflow and release.is_embargoed:
        return None
    return release


async def user_committees(asf_uid: str) -> list[tuple[str, str]]:
    results = []
    for committee in await user_committees_participant(asf_uid):
        results.append((committee.key, committee.name))
    return results


# This function cannot go in user.py because it causes a circular import
async def user_committees_committer(asf_uid: str, caller_data: db.Session | None = None) -> Sequence[sql.Committee]:
    async with db.ensure_session(caller_data) as data:
        return await data.committee(has_committer=asf_uid).all()


# This function cannot go in user.py because it causes a circular import
async def user_committees_member(asf_uid: str, caller_data: db.Session | None = None) -> Sequence[sql.Committee]:
    async with db.ensure_session(caller_data) as data:
        return await data.committee(has_member=asf_uid).all()


# This function cannot go in user.py because it causes a circular import
async def user_committees_participant(asf_uid: str, caller_data: db.Session | None = None) -> Sequence[sql.Committee]:
    async with db.ensure_session(caller_data) as data:
        return await data.committee(has_participant=asf_uid).all()


async def user_topnav(
    asf_uid: str, is_member: bool
) -> tuple[list[tuple[str, str, list[sql.Release]]], list[tuple[str, str]]]:
    via = sql.validate_instrumented_attribute
    user_projects = await user.projects(asf_uid)
    user_projects.sort(key=lambda p: p.display_name)

    active_phases = [
        sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
        sql.ReleasePhase.RELEASE_CANDIDATE,
        sql.ReleasePhase.RELEASE_PREVIEW,
    ]
    async with db.session() as data:
        stmt = (
            sqlmodel.select(sql.Release)
            .where(
                via(sql.Release.project_key).in_([p.key for p in user_projects]),
                via(sql.Release.phase).in_(active_phases),
            )
            .order_by(via(sql.Release.created).desc())
        )
        result = await data.execute(stmt)
        releases_by_project: dict[str, list[sql.Release]] = {}
        for release in result.scalars().all():
            releases_by_project.setdefault(release.project_key, []).append(release)

    unfinished: list[tuple[str, str, list[sql.Release]]] = []
    for project in user_projects:
        active_releases = releases_by_project.get(project.key, [])
        for release in active_releases:
            db.set_committed_value(release, "project", project)
        if not user.can_view_embargoed_release(project.committee, asf_uid, is_member=is_member):
            active_releases = [r for r in active_releases if (not r.is_embargoed)]
        if active_releases:
            unfinished.append((project.short_display_name, project.key, active_releases))
    return unfinished, [(p.key, p.display_name) for p in user_projects]


async def validate_trusted_jwt(publisher: str, jwt: str) -> tuple[github.TrustedPublisherPayload, str | None]:
    if publisher != "github":
        raise InteractionError(f"Publisher {publisher} not supported")
    payload = await jwtoken.verify_github_oidc(jwt)
    if payload.actor_id != GITHUB_TRUSTED_ROLE_NID:
        try:
            asf_uid = await ldap.github_to_apache(payload.actor_id)
        except ldap.LookupError as e:
            message = (
                f"GitHub account {payload.actor} (ID {payload.actor_id}) is not yet linked to an ASF user "
                "in gitbox.apache.org/boxer"
            )
            raise errors.ASFQuartException(message, errorcode=403) from e
        except ldap.UnavailableError as e:
            log.warning(f"Refusing a GitHub workflow token from {payload.actor} because LDAP is unavailable: {e}")
            raise errors.ASFQuartException("ATR could not reach LDAP to check the GitHub account", errorcode=503) from e
    elif payload.repository != GITHUB_TRUSTED_ROLE_REPOSITORY:
        message = f"Trusted role tokens are only accepted from {GITHUB_TRUSTED_ROLE_REPOSITORY}"
        raise errors.ASFQuartException(message, errorcode=403)
    else:
        asf_uid = None
    return payload, asf_uid


async def version_settings(
    project_key: str, version: str, caller_data: db.Session | None = None
) -> cycles.ReleaseSettings:
    """The settings a release of this version uses, or would use if there is no release yet."""
    async with db.ensure_session(caller_data) as data:
        project = await data.project(key=str(project_key)).demand(InteractionError(f"Project {project_key} not found"))
        # A release is in the cycle stored on it, so that this and release_settings give one answer
        release = await data.release(
            key=sql.release_key(str(project_key), version), _project=False, _committee=False
        ).get()
        if release is not None:
            return await _cycle_settings(project.key, cycles.release_cycle(release), data)
        try:
            cycle = cycles.cycle_name_for_version(project, version)
        except ValueError:
            cycle = cycles.DEFAULT_CYCLE
        return await _cycle_settings(project.key, cycle, data)


def vote_end_get(latest_vote_task: sql.Task | None) -> datetime.datetime | None:
    if latest_vote_task is None:
        return None
    result = latest_vote_task.result
    if not isinstance(result, results.VoteInitiate):
        return None
    try:
        naive = datetime.datetime.strptime(result.vote_end, "%Y-%m-%d %H:%M:%S UTC")
        return naive.replace(tzinfo=datetime.UTC)
    except ValueError, AttributeError:
        return None


async def vote_identifications(release_key: str) -> Sequence[sql.VoteIdentification]:
    async with db.session() as data:
        return await data.vote_identification(release_key=release_key).all()


async def vote_interpretations(release_key: str) -> Sequence[sql.VoteInterpretation]:
    async with db.session() as data:
        return await data.vote_interpretation(release_key=release_key).all()


def vote_pass_fail_allowed(latest_vote_task: sql.Task | None) -> bool:
    vote_end = vote_end_get(latest_vote_task)
    if vote_end is None:
        return False
    return datetime.datetime.now(datetime.UTC) >= vote_end


def vote_period_end(latest_vote_task: sql.Task | None) -> datetime.datetime | None:
    if latest_vote_task is None:
        return None
    if latest_vote_task.task_args.get("vote_duration") == 0:
        return datetime.datetime.now(datetime.UTC)
    return vote_end_get(latest_vote_task)


def vote_resolution_bypass(release: sql.Release, asf_uid: str | None) -> bool:
    conf = config.get()
    app_host = conf.APP_HOST.split(":", 1)[0]
    if app_host == _ATR_DEV_VOTE_RESOLUTION_BYPASS_HOST:
        return user.is_admin(asf_uid) and (release.project.committee_key == _TOOLING_COMMITTEE_KEY)
    return (not config.is_production_mode()) or (
        (release.project_key == "tooling-presentations") and conf.PRESENTATIONS_VOTE_RESOLUTION_BYPASS
    )


def vote_result_default_recipients(
    release: sql.Release, settings: cycles.ReleaseSettings
) -> tuple[list[str], list[str]]:
    """The cc and bcc a vote result gets when nobody picks them."""
    # A podling's second round runs on the Incubator's list, so the podling's own defaults aren't added
    if trusted_vote_round(release) == 2:
        return [], []
    _, cc, bcc = settings.policy_recipients(sql.RecipientAction.VOTE_RESULT)
    return cc, bcc


async def wait_for_task(
    task: sql.Task,
    caller_data: db.Session | None = None,
    desired_status: sql.TaskStatus = sql.TaskStatus.COMPLETED,
    timeout_s: int = 10,
) -> bool:
    # We must wait until the sbom_task is complete before we can queue checks
    # Maximum wait time is 60 * 100ms = 6000ms
    log.info(f"Waiting for task {task.id} to complete")
    async with db.ensure_session(caller_data) as data:
        t = await data.task(id=task.id).get()
        if t is None:
            return False
        for _attempt in range(timeout_s * 10):
            await data.refresh(t)
            if t.status in (sql.TaskStatus.FAILED, sql.TaskStatus.BROKEN):
                raise InteractionError(f"Task {task.id} failed with error {t.error}")
            if t.status == desired_status:
                return True
            # Wait 100ms before checking again
            await asyncio.sleep(0.1)
    return False


def _archive_or_delete_eligibility_error(
    project: sql.Project,
    action: sql.ApprovalAction,
    active_sibling_count: int,
    *,
    completing: bool,
    requested_at: datetime.datetime | None,
) -> str | None:
    if not project.is_active:
        return f"Project '{project.key}' is not active."
    if active_sibling_count <= 1:
        return f"Project '{project.key}' is the only active project in its committee."
    releases = project.releases_including_embargoed
    if action == sql.ApprovalAction.DELETE:
        if releases:
            return f"Project '{project.key}' has releases and cannot be deleted."
        return None
    if (not completing) and (not releases):
        return f"Project '{project.key}' has no releases to archive."
    active_releases = [
        r for r in releases if (r.phase != sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT) and (not r.is_archived)
    ]
    if active_releases:
        return f"Project '{project.key}' has active releases and cannot be archived."
    if not completing:
        return None
    new_drafts = [r for r in releases if (requested_at is None) or (r.created > requested_at)]
    if new_drafts:
        return (
            f"Project '{project.key}' has {util.plural(len(new_drafts), 'draft release')} created after the"
            " approval vote was requested. Delete them before completing the archival."
        )
    return None


async def _check_results_query(
    data: db.Session,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision_number: safe.RevisionNumber,
    checker: str | None,
    include_legacy_revision_results: bool,
    rel_path: str | None,
) -> db.Query[sql.CheckResult] | None:
    file_path_checks = await attestable.load_checks(project_key, version_key, revision_number)
    check_hashes: list[str] = []
    if file_path_checks:
        if rel_path is not None:
            path_keys = ("", str(rel_path))
        else:
            path_keys = tuple(file_path_checks.keys())
        for path_key in path_keys:
            for checker_key, check_hash in file_path_checks.get(path_key, {}).items():
                if (checker is None) or (checker_key == checker):
                    check_hashes.append(check_hash)

    checker_arg = checker if checker is not None else db.NOT_SET
    if check_hashes:
        return data.check_result(
            inputs_hash_in=check_hashes,
            checker=checker_arg,
            primary_rel_path=rel_path or db.NOT_SET,
        )
    if not include_legacy_revision_results:
        return None
    release = await data.release(project_key=str(project_key), version=str(version_key)).get()
    if release is None:
        return None
    return data.check_result(
        release_key=release.key,
        revision_number=str(revision_number),
        checker=checker_arg,
        primary_rel_path=rel_path or db.NOT_SET,
    )


def _ci_builds_refusal(committee: sql.Committee) -> str:
    committee_url = util.absolute_url(f"/committees/{committee.key}")
    if not committee.github_oidc_enabled:
        return (
            f"The {committee.key} PMC has not allowed uploads from GitHub Actions. "
            f"A PMC member can allow them at {committee_url}"
        )
    return (
        f"The {committee.key} PMC has no automated release signing key, so ATR does not accept uploads "
        f"from GitHub Actions for its projects. See {committee_url}"
    )


async def _compose_project_from_workflow(payload: github.TrustedPublisherPayload) -> sql.Project:
    """Find the project of an upload that gives no project key, by its workflow path."""
    try:
        project = await _trusted_project(payload.repository, payload.workflow_ref, TrustedProjectPhase.COMPOSE)
    except ReleasePolicyNotFoundError as e:
        raise errors.ASFQuartException("The request has no project key", errorcode=403) from e
    log.info(f"GitHub workflow token from {payload.repository} gave no project, and resolved to {project.key}")
    return project


async def _cycle_settings(project_key: str, cycle: str, caller_data: db.Session | None) -> cycles.ReleaseSettings:
    async with db.ensure_session(caller_data) as data:
        # The settings fall back on the committee and the policy, so both are loaded here whatever the caller has loaded
        project = await data.project(key=str(project_key), _committee=True, _release_policy=True).demand(
            InteractionError(f"Project {project_key} not found")
        )
        overrides = await data.cycle_overrides(project_key=str(project_key), cycle=cycle).get()
    return cycles.ReleaseSettings(project, overrides)


def _content_in_progress() -> sqlalchemy.Subquery:
    """Select the size of each distinct content of each release in progress, with its project."""
    via = sql.validate_instrumented_attribute
    # A row is also written when only the metadata of a file changes, so content can repeat
    return (
        sqlmodel.select(
            via(sql.Release.project_key).label("project_key"),
            sqlalchemy.func.max(via(sql.ReleaseFileState.size)).label("size"),
        )
        .join(sql.ReleaseFileState, via(sql.Release.key) == via(sql.ReleaseFileState.release_key))
        .where(
            via(sql.Release.phase) != sql.ReleasePhase.RELEASE,
            via(sql.ReleaseFileState.present).is_(True),
        )
        .group_by(via(sql.Release.key), via(sql.ReleaseFileState.content_hash))
        .subquery()
    )


async def _gate_release_voted(release: sql.Release, uploaded_revision: safe.RevisionNumber) -> bool:
    if (release.phase not in _VOTED_PHASES) or (release.voted_revision_number is None):
        return False
    project_key, version_key = release.safe_project_key, release.safe_version_key
    uploaded = await attestable.load(project_key, version_key, uploaded_revision)
    voted = await attestable.load(project_key, version_key, safe.RevisionNumber(release.voted_revision_number))
    if (uploaded is None) or (voted is None):
        return False
    uploaded_hashes = attestable.path_hashes(uploaded)
    return bool(uploaded_hashes) and (uploaded_hashes.items() <= attestable.path_hashes(voted).items())


async def _gate_run_voted(data: db.Session, project_key: str, repository: str, run_id: int) -> bool:
    uploaded = False
    for release in await data.release(project_key=project_key, _project=False, _committee=False).all():
        latest = await attestable.latest_github_tp_revision(release.safe_project_key, release.safe_version_key)
        if latest is None:
            continue
        revision, payload = latest
        if (payload.repository.lower() != repository.lower()) or (payload.run_id != str(run_id)):
            continue
        if not await _gate_release_voted(release, revision):
            return False
        uploaded = True
    return uploaded


def _svn_publish_result(task: sql.Task) -> results.SvnPublish | None:
    result = task.result
    if isinstance(result, results.SvnPublish):
        return result
    if isinstance(result, dict):
        candidate = dict(result)
        candidate.pop("target_url", None)
        try:
            parsed = results.ResultsAdapter.validate_python(candidate)
        except pydantic.ValidationError:
            return None
        if isinstance(parsed, results.SvnPublish):
            return parsed
    return None


def _unarchive_eligibility_error(project: sql.Project) -> str | None:
    if project.status != sql.ProjectStatus.DORMANT:
        return f"Project '{project.key}' is not dormant, so it can't be restored."
    return None


async def _trusted_ballot_details_from_ballots(
    release: sql.Release,
    ballots: Sequence[sql.BallotPaper],
    *,
    expected_vote_round: int | object | None = _NO_EXPECTED_VOTE_ROUND,
    caller_data: db.Session | None = None,
) -> tuple[list[TrustedBallotDetail], TrustedVoteSummary]:
    if release.committee is None:
        raise ValueError(errors.RELEASE_NO_COMMITTEE)
    active_round = trusted_vote_round(release)
    details: list[TrustedBallotDetail] = []
    summary = TrustedVoteSummary()
    for ballot in ballots:
        round_mismatch = (expected_vote_round is not _NO_EXPECTED_VOTE_ROUND) and (
            ballot.vote_round != expected_vote_round
        )
        if round_mismatch:
            raise ValueError("Trusted ballot vote round does not match the active vote round")
        if caller_data is None:
            is_binding, _binding_committee = await user.is_binding_for_release(
                release.committee,
                ballot.voter_asf_uid,
                active_round,
                project_key=release.project_key,
            )
        else:
            is_binding, _binding_committee = await user.is_binding_for_release(
                release.committee,
                ballot.voter_asf_uid,
                active_round,
                project_key=release.project_key,
                caller_data=caller_data,
            )
        _trusted_summary_add(summary, ballot.choice, is_binding)
        binding_label, non_binding_label = user.binding_terminology(active_round)
        details.append(
            TrustedBallotDetail(
                cast_at=ballot.created,
                choice=ballot.choice,
                comment=ballot.comment,
                is_binding=is_binding,
                receipt_message_id=ballot.receipt_message_id,
                revision_number_at_cast=ballot.safe_revision_number_at_cast,
                status_label=binding_label if is_binding else non_binding_label,
                voter_asf_uid=ballot.voter_asf_uid,
                voter_fullname=ballot.voter_fullname,
                vote_round=ballot.vote_round,
            )
        )
    return details, summary


async def _trusted_dist_lookup(
    asf_uid: str,
    phase: TrustedProjectPhase,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> tuple[sql.Project, sql.Release]:
    """Shared project + release + phase lookup for dist-style trusted calls."""
    async with db.session() as db_data:
        project = await db_data.project(key=str(project_key), _committee=True).demand(
            InteractionError(f"Project {project_key} does not exist")
        )
        release = await db_data.release(project_key=str(project_key), version=str(version_key)).get()
        if not release:
            raise InteractionError(f"Release {version_key} does not exist in project {project_key}")
        if (phase == TrustedProjectPhase.COMPOSE) and (release.phase != sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT):
            raise InteractionError(f"Release {version_key} is not in compose phase")
        if (phase == TrustedProjectPhase.VOTE) and (release.phase != sql.ReleasePhase.RELEASE_CANDIDATE):
            raise InteractionError(f"Release {version_key} is not in vote phase")
        if (phase == TrustedProjectPhase.FINISH) and (release.phase != sql.ReleasePhase.RELEASE_PREVIEW):
            raise InteractionError(f"Release {version_key} is not in finish phase")
    return project, release


async def _trusted_project(repository: str, workflow_ref: str, phase: TrustedProjectPhase) -> sql.Project:
    # Debugging
    log.info(f"GitHub OIDC JWT payload: {repository} {workflow_ref}")
    workflow_path = _trusted_project_checks(repository, workflow_ref)

    rpnf_error = ReleasePolicyNotFoundError(
        f"Release policy for {repository} and {phase.value} workflow path {workflow_path} not found"
    )
    # TODO: If a policy is reused between projects, we can't get the project
    async with db.session() as db_data:
        match phase:
            case TrustedProjectPhase.COMPOSE:
                # Searches in the workflow paths a project restricts its uploads to
                matches = await _trusted_project_upload_matches(db_data, workflow_path, repository)
            case TrustedProjectPhase.VOTE:
                # Searches in github_*vote*_workflow_path
                policies = await db_data.release_policy(github_vote_workflow_path_has=workflow_path).all()
                matches = await _trusted_project_matches(db_data, policies, repository)
            case TrustedProjectPhase.FINISH:
                # Searches in github_*finish*_workflow_path
                policies = await db_data.release_policy(github_finish_workflow_path_has=workflow_path).all()
                matches = await _trusted_project_matches(db_data, policies, repository)
    if not matches:
        raise rpnf_error
    # Two projects with the same repository and workflow can't be told apart, so neither is chosen
    if len(matches) > 1:
        keys = ", ".join(sorted(project.key for project in matches))
        raise InteractionError(f"{repository} and {workflow_path} match more than one project: {keys}")
    project = matches[0]
    if project.committee is None:
        raise InteractionError(f"Project {project.key} has no committee")
    if not await _trusted_project_enabled(project.committee.key, phase):
        raise InteractionError(f"Project {project.key} is not in a committee that can make automated releases")
    return project


def _trusted_project_checks(repository: str, workflow_ref: str) -> str:
    if not repository.startswith("apache/"):
        raise InteractionError("Repository must start with 'apache/'")
    if not workflow_ref.startswith(repository + "/"):
        raise InteractionError(f"Workflow ref must start with repository, got {workflow_ref}")
    workflow_path_at = workflow_ref.removeprefix(repository + "/")
    if "@" not in workflow_path_at:
        raise InteractionError(f"Workflow path must contain '@', got {workflow_path_at}")
    workflow_path = workflow_path_at.rsplit("@", 1)[0]
    if not workflow_path.startswith(".github/workflows/"):
        raise InteractionError(f"Workflow path must start with '.github/workflows/', got {workflow_path}")
    return workflow_path


async def _trusted_project_enabled(committee_key: str, phase: TrustedProjectPhase) -> bool:
    if phase is TrustedProjectPhase.COMPOSE:
        return await ci_builds_enabled(committee_key)
    # The committee's setting is about uploads. After the vote a workflow needs the signing key and nothing more
    return committee_key in await automated_release_signing_committees()


async def _trusted_project_matches(
    db_data: db.Session, policies: Sequence[sql.ReleasePolicy], repository: str
) -> list[sql.Project]:
    matches: list[sql.Project] = []
    for policy in policies:
        project = await db_data.project(release_policy_id=policy.id).get()
        # A policy with no project can't be the one a workflow is acting for, so it mustn't spoil the lookup
        if project is None:
            log.warning(f"Release policy {policy.id} lists a workflow path but has no project")
            continue
        # A named repository pins the workflow to it - an empty one means any repository the metadata lists
        if policy.github_repository_name:
            allowed = {"apache/" + policy.github_repository_name}
        else:
            allowed = project.github_repositories
        if repository in allowed:
            matches.append(project)
    return matches


async def _trusted_project_upload_matches(
    db_data: db.Session, workflow_path: str, repository: str
) -> list[sql.Project]:
    matches: list[sql.Project] = []
    for options in await db_data.project_security_options(github_upload_workflow_paths_has=workflow_path).all():
        # The query matches on the stored text, so a longer path that contains this one gets this far
        if workflow_path not in options.github_upload_workflow_paths:
            continue
        project = await db_data.project(key=options.project_key, _committee=True, _release_policy=True).get()
        if project is None:
            continue
        # A repository on the policy pins the workflow to it - without one, any repository the metadata lists will do
        if project.policy_github_repository_name:
            allowed = {"apache/" + project.policy_github_repository_name}
        else:
            allowed = project.github_repositories
        if repository.lower() in {name.lower() for name in allowed}:
            matches.append(project)
    return matches


def _trusted_summary_add(summary: TrustedVoteSummary, choice: sql.VoteChoice, is_binding: bool) -> None:
    match choice:
        case sql.VoteChoice.YES:
            if is_binding:
                summary.binding_votes_yes += 1
            else:
                summary.non_binding_votes_yes += 1
        case sql.VoteChoice.ABSTAIN:
            if is_binding:
                summary.binding_votes_abstain += 1
            else:
                summary.non_binding_votes_abstain += 1
        case sql.VoteChoice.NO:
            if is_binding:
                summary.binding_votes_no += 1
            else:
                summary.non_binding_votes_no += 1


async def _upload_restrictions_check(project: sql.Project, payload: github.TrustedPublisherPayload) -> None:
    async with db.session() as data:
        options = await data.project_security_options(project_key=project.key).get()
    if options is None:
        return
    problem = upload_restrictions.problem(options, payload.repository, payload.workflow_ref, payload.ref)
    if problem is not None:
        raise errors.ASFQuartException(
            f"{problem}. A member of the {project.committee_key} PMC can change the GitHub OIDC restrictions of "
            f"project '{project.key}' in ATR.",
            errorcode=403,
        )
