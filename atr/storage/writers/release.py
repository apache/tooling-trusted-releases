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

# Removing this will cause circular imports
from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import datetime
import pathlib
import stat
import tempfile
from typing import TYPE_CHECKING, Any, Final

import aiofiles.os
import aioshutil
import sqlalchemy
import sqlalchemy.dialects.sqlite as sqlite
import sqlalchemy.engine as engine
import sqlmodel

import atr.analysis as analysis
import atr.attestable as attestable
import atr.auditlog as auditlog
import atr.catalog_site as catalog_site
import atr.classify as classify
import atr.config as config
import atr.constants as constants
import atr.construct as construct
import atr.cycles as cycles
import atr.db as db
import atr.db.interaction as interaction
import atr.hashes as hashes
import atr.log as log
import atr.models.api as api
import atr.models.args as args
import atr.models.attestable as attestable_models
import atr.models.github as github
import atr.models.results as results
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.validation as validation
import atr.paths as paths
import atr.quota as quota
import atr.shared.start as start
import atr.storage as storage
import atr.storage.datatypes as datatypes
import atr.svn as svn
import atr.tasks.checks as checks
import atr.tasks.checks.signature as signature
import atr.user as user
import atr.util as util

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence

    import werkzeug.datastructures as datastructures

SPECIAL_SUFFIXES: Final[frozenset[str]] = frozenset({".asc", ".sha256", ".sha512"})

_ACTIVITY_BUMP_PHASES: Final[frozenset[sql.ReleasePhase]] = frozenset(
    {
        sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
        sql.ReleasePhase.RELEASE_CANDIDATE,
        sql.ReleasePhase.RELEASE_PREVIEW,
    }
)
_SIGNATURE_CHECKER_KEY: Final[str] = checks.function_key(signature.check)

# Fallback cycle name when a catalogued version doesn't match the project's
# cycle_match, mirroring what cycle_name_for_version returns for simple projects
_CATALOGUE_DEFAULT_CYCLE: Final[str] = "default"


@dataclasses.dataclass(frozen=True)
class ArtifactInput:
    # One artifact row to catalogue, with its companions already paired by the
    # caller. The decomposition and pairing stay in the dist watcher; this is
    # just the typed handoff so catalogue_release never sees an untyped dict
    artifact_path: str
    classification: str
    # The file's directory under the dist root, as the watcher observed it
    download_path_suffix: str
    signature_path: str | None = None
    checksum_path: str | None = None
    sbom_path: str | None = None
    # The commit that put the file on dist and who made it, where the caller saw it
    svn_revision: int | None = None
    svn_committer: str | None = None


@dataclasses.dataclass(frozen=True)
class DeleteFileResult:
    # What the delete removed - a directory has no companion metadata, so the
    # count only ever moves for a real file. The handler needs the flag to word
    # its success message
    was_directory: bool
    metadata_files_deleted: int


async def archive_release_core(
    data: db.Session,
    write_as: storage.WriteAs,
    asf_uid: str,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    release: sql.Release,
    source: sql.ArchiveSource,
    when: datetime.datetime | None = None,
) -> str | None:
    # Only an announced release can be archived. The source is recorded so the removal
    # from SVN can be gated on it and a restore can refuse a release whose files have left dist.
    # The archive date is now, unless the files are known to have left dist earlier
    if release.phase != sql.ReleasePhase.RELEASE:
        return f"Release {project_key!s} {version_key!s} is not in the release phase"

    archive_date = when or datetime.datetime.now(datetime.UTC)
    via = sql.validate_instrumented_attribute
    update_stmt = (
        sqlmodel.update(sql.Release)
        .where(via(sql.Release.key) == release.key)
        .where(via(sql.Release.is_archived).is_(False))
        .values(archived=archive_date, is_archived=True, archive_source=source)
    )
    update_result = await data.execute_query(update_stmt)
    if getattr(update_result, "rowcount", 0) != 1:
        return f"Release {project_key!s} {version_key!s} is already archived"

    # The dist watcher archives a release because its files already left dist, so
    # there's nothing left to remove - every other source is a live release we're
    # taking out of the dist area.
    if source is not sql.ArchiveSource.DIST_WATCHER:
        queue_svn_unpublish(data, asf_uid, release)

    data.add(
        sql.LifecycleEvent(
            project_key=release.project_key,
            cycle_key=release.cycle_key,
            version_key=release.key,
            event=sql.LifecycleEventType.ARCHIVE,
            effective=archive_date,
            published=datetime.datetime.now(datetime.UTC),
        )
    )
    # Archiving flips a release from current to archived, so the catalog site
    # pages for its project need rewriting.
    await catalog_site.queue_regeneration(data, asf_uid, release.project_key)
    await data.commit()
    write_as.append_to_audit_log(
        asf_uid=asf_uid,
        project_key=str(project_key),
        version=str(version_key),
        archived=archive_date.isoformat(),
    )
    return None


def _assert_can_start(asf_uid: str, project: sql.Project) -> None:
    committee = project.committee
    if config.is_test_mode() and (committee is not None) and (committee.key == "test"):
        return
    display_name = project.display_name
    if committee is None:
        raise storage.AccessError(
            f"You must be a member or committer of the {display_name} committee to start a release draft.",
            status=403,
        )
    if (asf_uid in committee.committee_members) or (asf_uid in committee.committers):
        return
    raise storage.AccessError(
        f"You must be a member or committer of the {display_name} committee to start a release draft.",
        status=403,
    )


async def _assert_no_existing_release(
    data: db.Session, project: sql.Project, project_key: safe.ProjectKey, version: safe.VersionKey, asf_uid: str
) -> None:
    # TODO: Consider using Release.revision instead of ./latest
    release = await data.release(project_key=project.key, version=str(version)).get()
    if release is None:
        return
    if user.embargo_denies(release, asf_uid, is_member=False):
        raise storage.AccessError(f"A release for {project_key!s} {version} already exists.", status=409)
    match release.phase:
        case sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT:
            phase_desc = "A draft release (being composed)"
        case sql.ReleasePhase.RELEASE_CANDIDATE:
            phase_desc = "A release candidate (being voted on)"
        case sql.ReleasePhase.RELEASE_PREVIEW:
            phase_desc = "A release preview (being finished)"
        case sql.ReleasePhase.RELEASE:
            phase_desc = "A finished release"
    raise storage.AccessError(f"{phase_desc} for {project_key!s} {version} already exists.", status=409)


def _normalise_signature_field(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if (not stripped) or (stripped.lower() in {"unknown", "not available"}):
            return None
        return stripped
    if value is None:
        return None
    return str(value)


def queue_svn_unpublish(data: db.Session, asf_uid: str, release: sql.Release) -> None:
    # Queue a task to take the release's files out of the dist area.
    if not config.get().SVN_PUBLISH_URL:
        return
    data.add(
        sql.Task(
            status=sql.TaskStatus.QUEUED,
            task_type=sql.TaskType.SVN_UNPUBLISH,
            task_args=args.SvnUnpublish(
                asf_uid=asf_uid,
                project_key=safe.ProjectKey(release.project_key),
                version_key=safe.VersionKey(release.version),
            ).model_dump(),
            asf_uid=asf_uid,
            project_key=release.project_key,
            version_key=release.version,
        )
    )


def recorded_download_path_suffix(committee: sql.Committee, rows: Sequence[sql.Artifact]) -> safe.RelPath | None:
    # Where a release's rows say its files are, as a suffix under the committee's dist directory.
    # A publish puts every file in one directory, so rows that disagree, or that point outside
    # the committee's own directory, have no suffix to give
    directories = {row.download_path_suffix for row in rows}
    if len(directories) != 1:
        raise ValueError(f"the published files are recorded in {len(directories)} directories")
    directory = directories.pop()
    base = str(paths.committee_dist_relpath(committee))
    if directory == base:
        return None
    if (directory is None) or (not directory.startswith(f"{base}/")):
        raise ValueError(f"the published files are recorded outside {base}")
    return safe.RelPath(directory.removeprefix(f"{base}/"))


async def record_published_artifacts(
    data: db.Session,
    release: sql.Release,
    committee: sql.Committee,
    files_path: safe.StatePath,
    revision_number: safe.RevisionNumber,
    svn_revision: int,
    download_path_suffix: safe.RelPath | None,
    dated: datetime.datetime,
) -> None:
    # The managed rows for the files ATR put in SVN, one per artifact with its companions. They
    # are written when the release is published, so from then on there's a record of where its
    # files are, and they join the catalogue once the release is announced. Rows left by an
    # earlier run of the same publish are replaced. The caller commits
    via = sql.validate_instrumented_attribute
    await data.execute(
        sqlmodel.delete(sql.Artifact).where(
            via(sql.Artifact.release_key) == release.key, via(sql.Artifact.managed).is_(True)
        )
    )
    revision_seq = int(str(revision_number))
    signature_revision_number = await _signature_revision_number(data, release.key, revision_number)
    rel_paths = {str(p) async for p in util.paths_recursive(files_path)}
    classifications = await data.release_file_classifications_at(release.key, revision_seq)
    # The directory the files publish to under the dist root, the same for every artifact here
    dist_dir = str(paths.committee_dist_relpath(committee, download_path_suffix))

    for rel in sorted(rel_paths):
        if not analysis.is_artifact(rel):
            continue
        signature_path = f"{rel}.asc" if f"{rel}.asc" in rel_paths else None
        checksum_path: str | None = None
        for suffix in (".sha512", ".sha256"):
            candidate = f"{rel}{suffix}"
            if candidate in rel_paths:
                checksum_path = candidate
                break
        sbom_path: str | None = None
        for candidate in analysis.sbom_candidates(rel, analysis.SBOM_SUFFIXES):
            if candidate in rel_paths:
                sbom_path = candidate
                break
        fingerprint = (
            await _signature_fingerprint(data, release, signature_revision_number, signature_path)
            if signature_path is not None
            else None
        )
        signature_sha3 = (
            await hashes.file_sha3(str(files_path / signature_path)) if (signature_path is not None) else None
        )
        data.add(
            sql.Artifact(
                project_key=release.project_key,
                version=release.version,
                artifact_path=rel,
                release_key=release.key,
                key_fingerprint=fingerprint,
                signature_path=signature_path,
                signature_sha3_256=signature_sha3,
                checksum_path=checksum_path,
                sbom_path=sbom_path,
                classification=classifications.get(rel),
                svn_revision=svn_revision,
                download_path_suffix=dist_dir,
                managed=True,
                dated=dated,
            )
        )


def _unpublish_svn_error(exc: svn.CommandExecutionError, context: str) -> Exception:
    # A connection wobble or a stale baseline - a concurrent commit moved a path since we
    # listed it - clears on a retry, so defer it; anything else is terminal.
    message = svn.error_message(exc)
    log.error(f"SVN unpublish {context}: {exc.output}")
    if svn.retryable_error(exc):
        return datatypes.RetryableError(message)
    return datatypes.FailedError(message)


async def _signature_provenance_metadata_for(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    parent_revision: sql.Revision | None,
    signature_rel_path: pathlib.Path,
) -> dict[str, str] | None:
    if parent_revision is None:
        return None
    release_key = sql.release_key(str(project_key), str(version_key))
    parent_revision_number = parent_revision.safe_number
    parent_number = str(parent_revision_number)
    signature_rel_str = str(signature_rel_path)
    check_results = await interaction.check_results_for_revision(
        project_key,
        version_key,
        parent_revision_number,
        checker=_SIGNATURE_CHECKER_KEY,
        include_legacy_revision_results=True,
        rel_path=signature_rel_str,
    )
    if not check_results:
        log.info(
            "SHA512 generation proceeding without signature provenance"
            f" release={release_key} revision={parent_number} path={signature_rel_str}"
        )
        return None
    latest = check_results[0]
    latest_message = latest.message.strip() if isinstance(getattr(latest, "message", None), str) else None
    log.info(
        "SHA512 generation found signature check result"
        f" release={release_key} revision={parent_number} path={signature_rel_str}"
        f" result_revision={latest.revision_number}"
        f" status={latest.status.value} message={latest_message!r}"
    )
    if latest.status != sql.CheckResultStatus.NOTE:
        return None
    payload = latest.data if isinstance(latest.data, dict) else {}
    metadata = {"signature_path": signature_rel_str}
    for key in ("fingerprint", "key_id", "timestamp", "username"):
        if (value := _normalise_signature_field(payload.get(key))) is not None:
            metadata[key] = value
    return metadata


async def _signature_fingerprint(
    data: db.Session,
    release: sql.Release,
    revision_number: safe.RevisionNumber,
    signature_path: str,
) -> str | None:
    check_results = await interaction.check_results_for_revision(
        release.safe_project_key,
        release.safe_version_key,
        revision_number,
        checker=_SIGNATURE_CHECKER_KEY,
        rel_path=signature_path,
        include_legacy_revision_results=True,
        caller_data=data,
    )
    for result in check_results:
        if result.status != sql.CheckResultStatus.NOTE:
            continue
        payload = result.data if isinstance(result.data, dict) else {}
        candidate = payload.get("fingerprint")
        if isinstance(candidate, str) and (stripped := candidate.strip()):
            fingerprint = stripped.lower()
            # A signer's SigningKey rows are derived when its key is imported, so this is not
            # expected to be reached; it only stops a key we somehow cannot model from failing the
            # whole publish
            via = sql.validate_instrumented_attribute
            modelled = await data.execute(
                sqlmodel.select(via(sql.SigningKey.fingerprint)).where(via(sql.SigningKey.fingerprint) == fingerprint)
            )
            if modelled.scalar_one_or_none() is not None:
                return fingerprint
            log.warning(f"{fingerprint} verified but has no SigningKey row; recording the artifact unattributed")
            return None
    return None


async def _signature_revision_number(
    data: db.Session, release_key: str, revision_number: safe.RevisionNumber
) -> safe.RevisionNumber:
    revision = await data.revision(
        release_key=release_key,
        number=str(revision_number),
        _parent=True,
    ).get()
    if (
        (revision is not None)
        and (revision.phase != sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        and (revision.parent is not None)
    ):
        return revision.parent.safe_number
    return revision_number


async def _start_release(
    data: db.Session,
    write: storage.Write,
    write_as: storage.WriteAsCommitteeParticipant,
    asf_uid: str,
    project_key: safe.ProjectKey,
    version: safe.VersionKey,
    auto_archive: bool,
    expedited: bool,
    download_path_suffix: str | None = None,
) -> tuple[sql.Release, sql.Project]:
    """Creates the initial release draft record and revision directory."""
    await data.begin_immediate()
    project = await data.project(
        key=str(project_key), status=sql.ProjectStatus.ACTIVE, _committee=True, _release_policy=True
    ).get()
    if not project:
        raise storage.AccessError(f"Project {project_key} not found", status=404)

    _assert_can_start(asf_uid, project)
    if missing := start.missing_release_metadata(project):
        raise storage.AccessError(
            f"Project metadata incomplete, cannot start a release: {', '.join(missing)}", status=400
        )
    if expedited and (project.committee is not None) and project.committee.is_podling:
        raise storage.AccessError("Expedited releases are not available for podling projects.", status=400)
    await _assert_no_existing_release(data, project, project_key, version, asf_uid)
    in_progress = await interaction.releases_in_progress_count(data, project.key)
    if (violation := quota.project_releases_violation(in_progress, quota.limits_for(project))) is not None:
        raise storage.QuotaExceededError(violation)
    _validate_version(project, version)
    try:
        cycle_key = await cycles.ensure_project_cycle(data, project, str(version))
    except ValueError as exc:
        raise storage.AccessError(str(exc)) from exc

    now = datetime.datetime.now(datetime.UTC)
    # Looked up before the release is added, so this draft doesn't count as earlier use
    new_committee: sql.Committee | None = None
    if (
        (not expedited)
        and (project.committee is not None)
        and (not await interaction.committee_has_used_atr(data, project.committee.key))
    ):
        new_committee = project.committee
    # Null defers to the project policy default; keep it null when the release manager left
    # the pre-filled policy value untouched, so we don't pin a stale copy of the template
    if (download_path_suffix is None) or (download_path_suffix == project.policy_download_path_suffix):
        download_path_override = None
    else:
        download_path_override = download_path_suffix
    release = sql.Release(
        phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
        project_key=project.key,
        project=project,
        version=str(version),
        cycle_key=cycle_key,
        archive_prior_release=auto_archive,
        expedited=expedited,
        created=now,
        activity_at=now,
        download_path_suffix=download_path_override,
    )
    write.ensure_release_writable(release)
    data.add(release)
    if new_committee is not None:
        notice = construct.first_draft_notification(new_committee, project, str(version), asf_uid, now)
        data.add(
            sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.MESSAGE_SEND,
                task_args=notice.as_task_args(),
                asf_uid=asf_uid,
                project_key=project.key,
                version_key=str(version),
            )
        )
    await data.commit()
    await data.refresh(release)

    description = "Creation of empty release candidate draft through web interface"
    await write_as.revision.create_revision_with_quarantine(
        project_key,
        version,
        asf_uid,
        allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
        description=description,
    )
    write_as.append_to_audit_log(
        asf_uid=asf_uid,
        project_key=project.key,
        version=str(version),
        created=release.created.isoformat(),
    )
    return release, project


def _validate_version(project: sql.Project, version: safe.VersionKey) -> None:
    # TODO: We should check that it's bigger than the current version. We
    # have the packaging library as a dependency, but it's Python specific.
    if version_key_error := util.version_key_error(str(version)):
        raise storage.AccessError(f'Invalid version name "{version!s}": {version_key_error}', status=400)
    if project.version_pattern is None:
        return
    try:
        pattern = validation.compile_project_pattern(project.version_pattern)
    except ValueError as exc:
        raise storage.AccessError(f"The project's version pattern is invalid: {exc}", status=400) from exc
    if pattern.fullmatch(str(version)) is None:
        raise storage.AccessError(
            f'Version "{version!s}" does not match the project\'s version pattern',
            status=400,
        )


class GeneralPublic:
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsGeneralPublic,
        data: db.Session,
    ) -> None:
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        self.__asf_uid = write.authorisation.asf_uid


class FoundationCommitter(GeneralPublic):
    def __init__(self, write: storage.Write, write_as: storage.WriteAsFoundationCommitter, data: db.Session) -> None:
        super().__init__(write, write_as, data)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid


class CommitteeParticipant(FoundationCommitter):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsCommitteeParticipant,
        data: db.Session,
        committee_key: str,
    ) -> None:
        super().__init__(write, write_as, data)
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key

    async def bump_activity(self, project_key: safe.ProjectKey, version_key: safe.VersionKey) -> sql.Release:
        release = await self.__data.release(
            project_key=str(project_key), version=str(version_key), _committee=True
        ).demand(storage.AccessError(f"Release '{project_key!s} {version_key!s}' not found.", status=404))
        storage.ensure_project_active(release.project)
        self.__write.ensure_release_writable(release)
        ineligible_phase = release.phase not in _ACTIVITY_BUMP_PHASES
        if ineligible_phase:
            raise storage.AccessError(
                f"Release phase {release.phase.value} is not eligible for activity reset", status=409
            )
        now = datetime.datetime.now(datetime.UTC)
        previous_activity_at = release.activity_at
        via = sql.validate_instrumented_attribute
        release_activity_at = via(sql.Release.activity_at)
        activity_at_value = sqlalchemy.case(
            (release_activity_at > now, release_activity_at),
            else_=now,
        )
        result = await self.__data.execute(
            sqlmodel.update(sql.Release)
            .where(
                via(sql.Release.key) == release.key,
                via(sql.Release.phase).in_(_ACTIVITY_BUMP_PHASES),
            )
            .values(activity_at=activity_at_value, inactivity_notice_key=None)
        )
        if getattr(result, "rowcount", 0) != 1:
            await self.__data.rollback()
            raise storage.AccessError("The release state has changed, please refresh and try again", status=409)
        await self.__data.refresh(release)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version=str(version_key),
            previous_activity_at=previous_activity_at.isoformat(),
            activity_at=release.activity_at.isoformat(),
        )
        return release

    async def set_archive_sources(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        sources: Sequence[api.SourceDeclaration],
        expected_revision: safe.RevisionNumber | None = None,
    ) -> sql.Revision:
        if not sources:
            raise storage.AccessError("No archives were given to declare a source for", status=400)
        if len({declaration.relpath for declaration in sources}) != len(sources):
            raise storage.AccessError("Each archive can only be declared once", status=400)
        release = await self.__data.release(project_key=str(project_key), version=str(version_key)).demand(
            storage.AccessError("Release not found", status=404)
        )
        unknown = {declaration.repository for declaration in sources} - release.project.github_repositories
        if unknown:
            raise storage.AccessError(
                f"Not one of this project's GitHub repositories: {', '.join(sorted(unknown))}", status=400
            )
        if release.latest_revision_number is None:
            raise storage.AccessError("This draft has no files yet", status=404)
        # The declarations are checked against the revision the caller was looking at, and the new
        # revision is only made if that is still the latest - a declaration is about one particular upload
        revision_number = expected_revision or release.safe_latest_revision_number
        await self.__check_source_archives(project_key, version_key, revision_number, sources)
        description = (
            f"Source declared for {sources[0].relpath}"
            if (len(sources) == 1)
            else f"Source declared for {len(sources)} archives"
        )
        try:
            result = await self.__write_as.revision.create_revision_with_quarantine(
                project_key,
                version_key,
                self.__asf_uid,
                allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
                description=description,
                expected_revision=revision_number,
                path_sources={
                    declaration.relpath: attestable_models.ArchiveSourceV2(
                        repository=declaration.repository, commit=str(declaration.commit)
                    )
                    for declaration in sources
                },
            )
        except (datatypes.FailedError, datatypes.RevisionMismatchError) as e:
            raise storage.AccessError(str(e), status=409) from e
        except ValueError as e:
            raise storage.AccessError(str(e), status=400) from e
        if isinstance(result, sql.Quarantined):
            raise storage.AccessError("Source archives need validation before their source can be set", status=409)
        return result

    async def __check_source_archives(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        revision_number: safe.RevisionNumber,
        sources: Sequence[api.SourceDeclaration],
    ) -> None:
        recorded = await attestable.load(project_key, version_key, revision_number)
        if not isinstance(recorded, attestable_models.AttestableV2):
            raise storage.AccessError(f"Revision {revision_number} was not found", status=404)
        for declaration in sources:
            entry = recorded.paths.get(str(declaration.relpath))
            if entry is None:
                raise storage.AccessError(f"{declaration.relpath} is not in this draft", status=404)
            if entry.classification != classify.FileType.SOURCE.value:
                raise storage.AccessError(f"{declaration.relpath} is not a source archive", status=400)

    async def set_commit_hash(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        commit_hash: str | None,
    ) -> sql.Release:
        release = await self.__data.release(project_key=str(project_key), version=str(version_key)).demand(
            storage.AccessError("Release not found", status=404)
        )
        # With several repositories a release level commit means nothing, so the caller is told rather than ignored
        if len(release.project.github_repositories) > 1:
            raise storage.AccessError(
                "This project has several GitHub repositories, so declare the source of each archive instead",
                status=400,
            )
        try:
            if commit_hash is not None:
                commit_hash = str(safe.CommitHash(commit_hash))
            await self.__write_as.revision.create_revision_with_quarantine(
                project_key,
                version_key,
                self.__asf_uid,
                allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
                description="Source commit updated",
                source_override=commit_hash,
            )
        except datatypes.FailedError as e:
            raise storage.AccessError(str(e), status=409) from e
        except ValueError as e:
            raise storage.AccessError(str(e), status=400) from e
        self.__data.expire_all()
        return await self.__data.release(project_key=str(project_key), version=str(version_key)).demand(
            storage.AccessError("Release not found", status=404)
        )

    async def delete(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        phase: db.Opt[sql.ReleasePhase] = db.NOT_SET,
    ) -> str | None:
        """Handle the deletion of database records and filesystem data for a release."""
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release = await self.__data.release(
                project_key=str(project_key), version=str(version), phase=phase, _committee=True
            ).demand(storage.AccessError(f"Release '{project_key!s} {version!s}' not found.", status=404))
            storage.ensure_project_active(release.project)
            self.__write.ensure_release_writable(release)
        except Exception:
            await self.__data.rollback()
            raise
        # Once a release has been announced it can only be archived, never deleted
        if release.phase == sql.ReleasePhase.RELEASE:
            await self.__data.rollback()
            return f"Release '{project_key!s} {version!s}' has been announced; it can only be archived, not deleted."
        return await self.__delete_body(release, project_key, version)

    async def __delete_body(
        self,
        release: sql.Release,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
    ) -> str | None:
        release_dirs = [
            paths.release_directory_base(release),
            paths.get_attestable_dir() / str(project_key) / str(version),
            paths.get_archives_dir() / str(project_key) / str(version),
            paths.get_quarantined_dir() / str(project_key) / str(version),
        ]

        # Delete from the database using bulk SQL DELETE for efficiency
        log.info(f"Deleting database records for release: {project_key!s} {version!s}")

        # Bulk delete tasks
        # These is no cascade, so we must delete explicitly
        via = sql.validate_instrumented_attribute
        task_delete_stmt = sqlmodel.delete(sql.Task).where(
            via(sql.Task.project_key) == release.project.key,
            via(sql.Task.version_key) == release.version,
        )
        task_result = await self.__data.execute(task_delete_stmt)
        task_count = task_result.rowcount if isinstance(task_result, engine.CursorResult) else 0
        log.debug(f"Deleted {util.plural(task_count, 'task')} for {project_key!s} {version!s}")

        release_key = release.key

        # These deletes would also be performed by database cascade
        # We do them here before the commit instead to be explicit
        rfs_delete_stmt = sqlmodel.delete(sql.ReleaseFileState).where(
            via(sql.ReleaseFileState.release_key) == release_key,
        )
        rfs_result = await self.__data.execute(rfs_delete_stmt)
        rfs_count = rfs_result.rowcount if isinstance(rfs_result, engine.CursorResult) else 0
        log.debug(f"Deleted {util.plural(rfs_count, 'file state row')} for {project_key!s} {version!s}")

        await self.__data.delete(release)
        log.info(f"Deleted release record: {project_key!s} {version!s}")

        # In test mode, delete the counter for test committee releases
        # This allows revision numbers to be reused in testing
        committee = release.project.committee
        is_test_release = config.is_test_mode() and (committee is not None) and (committee.key == "test")
        if is_test_release:
            counter_delete_stmt = sqlmodel.delete(sql.RevisionCounter).where(
                via(sql.RevisionCounter.release_key) == release_key
            )
            await self.__data.execute(counter_delete_stmt)
            vote_counter_delete_stmt = sqlmodel.delete(sql.VoteCounter).where(
                via(sql.VoteCounter.release_key) == release_key
            )
            await self.__data.execute(vote_counter_delete_stmt)
            log.info(f"Deleted revision and vote counters for test release: {release_key}")

        # Filesystem deletions are more likely to have permission errors than database deletions
        # Therefore we do filesystem deletions first
        error = await self.__delete_release_data_filesystem(release_dirs, project_key, version)

        await self.__data.commit()

        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version=str(version),
            error=error,
        )
        return error

    async def __delete_release_data_filesystem(
        self, release_dirs: Sequence[safe.StatePath], project_key: safe.ProjectKey, version: safe.VersionKey
    ) -> str | None:
        delete_errors: list[str] = []
        for release_dir in release_dirs:
            if await aiofiles.os.path.isdir(release_dir):
                try:
                    log.info(f"Deleting filesystem directory: {release_dir}")
                    await util.delete_immutable_directory(
                        release_dir, reason=f"user {self.__asf_uid} is deleting release {project_key!s} {version!s}"
                    )
                    log.info(f"Successfully deleted directory: {release_dir}")
                except Exception as e:
                    log.exception(f"Error deleting filesystem directory {release_dir}:")
                    delete_errors.append(f"{release_dir}: {e!s}")
            else:
                log.warning(f"Filesystem directory not found, skipping deletion: {release_dir}")
        if delete_errors:
            return (
                f"Database records for '{project_key!s} {version!s}' deleted,"
                f" but failed to delete filesystem directories: {', '.join(delete_errors)}"
            )
        return None

    async def delete_file(
        self, project_key: safe.ProjectKey, version: safe.VersionKey, rel_path_to_delete: pathlib.Path
    ) -> DeleteFileResult:
        metadata_files_deleted = 0
        was_directory = False
        description = "File deletion through web interface"

        async def modify(path: safe.StatePath, _old_rev: sql.Revision | None) -> None:
            nonlocal metadata_files_deleted, was_directory
            # Uses new_revision_number for logging only
            # Path to delete within the new revision directory
            path_in_new_revision = path / rel_path_to_delete

            # Make sure the requested path is relative to the actual path
            resolved = await asyncio.to_thread(path_in_new_revision.path.resolve)
            resolved.relative_to(await asyncio.to_thread(path.path.resolve))

            # Check that the file exists in the new revision
            if not await aiofiles.os.path.exists(path_in_new_revision):
                # This indicates a potential severe issue with hard linking or logic
                log.error(f"SEVERE ERROR! File {rel_path_to_delete} not found in new revision before deletion")
                raise storage.AccessError("File to delete was not found in the new revision", status=500)

            # An empty directory shown in the file list needs rmdir, not remove
            # This will *only* succeed on an empty directory
            if await aiofiles.os.path.isdir(path_in_new_revision):
                await aiofiles.os.rmdir(path_in_new_revision)
                was_directory = True
                return

            # Check whether the file is an artifact
            if analysis.is_artifact(path_in_new_revision.path):
                # If so, delete all associated metadata files in the new revision
                async for p in util.paths_recursive(path_in_new_revision.parent):
                    # Construct full path within the new revision
                    metadata_path_obj = path / p
                    if p.as_path().name.startswith(rel_path_to_delete.name + "."):
                        await aiofiles.os.remove(metadata_path_obj)
                        metadata_files_deleted += 1

            # Delete the file
            await aiofiles.os.remove(path_in_new_revision)

        await self.__write_as.revision.create_revision_with_quarantine(
            project_key,
            version,
            self.__asf_uid,
            allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
            description=description,
            modify=modify,
        )
        return DeleteFileResult(was_directory=was_directory, metadata_files_deleted=metadata_files_deleted)

    async def generate_hash_file(
        self, project_key: safe.ProjectKey, version_key: safe.VersionKey, rel_path: pathlib.Path
    ) -> None:
        description = "Hash generation through web interface"

        async def modify(
            path: safe.StatePath, old_rev: sql.Revision | None
        ) -> dict[safe.RelPath, attestable_models.ProvenanceV2] | None:
            # Uses new_revision_number for logging only
            path_in_new_revision = path / rel_path

            # Make sure the requested path is relative to the actual path
            resolved = await asyncio.to_thread(path_in_new_revision.path.resolve)
            resolved.relative_to(await asyncio.to_thread(path.path.resolve))

            hash_path_rel_name = rel_path.name + ".sha512"
            hash_path_in_new_revision = path / rel_path.with_name(hash_path_rel_name)
            signature_rel_path = rel_path.with_name(rel_path.name + ".asc")
            signature_path_in_new_revision = path / signature_rel_path

            # Check that the source file exists in the new revision
            if not await aiofiles.os.path.exists(path_in_new_revision):
                log.error(f"Source file {rel_path} not found in new revision for hash generation.")
                raise storage.AccessError("Source file not found in the new revision.", status=500)

            # Check that the hash file does not already exist in the new revision
            if await aiofiles.os.path.exists(hash_path_in_new_revision):
                raise storage.AccessError("SHA512 file already exists", status=409)

            signature_metadata = None
            if await aiofiles.os.path.exists(signature_path_in_new_revision):
                signature_metadata = await _signature_provenance_metadata_for(
                    project_key=project_key,
                    version_key=version_key,
                    parent_revision=old_rev,
                    signature_rel_path=signature_rel_path,
                )

            hash_value, source_content_hash = await hashes.compute_sha512_and_content_hash(path_in_new_revision.path)

            async with aiofiles.open(hash_path_in_new_revision, "w") as f:
                await f.write(f"{hash_value}  {rel_path.name}\n")

            generated_rel = safe.RelPath(str(rel_path.parent / hash_path_rel_name))
            generator = attestable_models.GeneratorV2.SHA512_FROM_CONTENT
            metadata: dict[str, Any] = {
                "initiated_by": self.__asf_uid,
                "source_content_hashes": {str(rel_path): source_content_hash},
                "source_paths": [str(rel_path)],
            }
            if signature_metadata is not None:
                generator = attestable_models.GeneratorV2.SHA512_FROM_SIGNATURE
                metadata.update(signature_metadata)
            provenance = attestable_models.ProvenanceV2(generator=generator, metadata=metadata)
            return {generated_rel: provenance}

        await self.__write_as.revision.create_revision_with_quarantine(
            project_key,
            version_key,
            self.__asf_uid,
            allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
            description=description,
            modify=modify,
        )

    async def import_from_svn(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        svn_url: safe.RelPath,
        svn_revision: str,
        target_subdirectory: safe.RelPath | None,
    ) -> sql.Task:
        release = await self.__data.release(project_key=str(project_key), version=str(version_key)).demand(
            storage.AccessError(f"Release '{project_key!s} {version_key!s}' not found.", status=404)
        )
        storage.ensure_project_active(release.project)
        self.__write.ensure_release_writable(release)
        task_args = {
            "svn_url": svn_url,
            "revision": svn_revision,
            "target_subdirectory": str(target_subdirectory) if target_subdirectory else None,
            "project_key": project_key,
            "version_key": version_key,
            "asf_uid": self.__asf_uid,
        }
        svn_import_task = sql.Task(
            task_type=sql.TaskType.SVN_IMPORT_FILES,
            task_args=task_args,
            asf_uid=util.unwrap(self.__asf_uid),
            added=datetime.datetime.now(datetime.UTC),
            status=sql.TaskStatus.QUEUED,
            project_key=str(project_key),
            version_key=str(version_key),
        )
        self.__data.add(svn_import_task)
        await self.__data.commit()
        await self.__data.refresh(svn_import_task)
        return svn_import_task

    async def move_file(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        source_files_rel: list[safe.RelPath],
        target_dir_rel: safe.RelPath,
    ) -> tuple[str | None, list[str], list[str]]:
        description = "File move through web interface"
        moved_files_names: list[str] = []
        skipped_files_names: list[str] = []

        async def modify(path: safe.StatePath, _old_rev: sql.Revision | None) -> None:
            await self.__setup_revision(
                source_files_rel,
                target_dir_rel,
                path,
                moved_files_names,
                skipped_files_names,
            )

        try:
            await self.__write_as.revision.create_revision_with_quarantine(
                project_key,
                version_key,
                self.__asf_uid,
                allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
                description=description,
                modify=modify,
            )
        except datatypes.FailedError as e:
            return str(e), moved_files_names, skipped_files_names
        return None, moved_files_names, skipped_files_names

    async def start_vote_no_commit(  # noqa: C901
        self,
        release_key: safe.ReleaseKey,
        expected_revision: safe.RevisionNumber | None,
        *,
        expected_vote_mode: sql.VoteMode | None = None,
        promote: bool,
        expected_podling_thread_id: str | None = None,
        acknowledged_concerns: frozenset[str] = frozenset(),
    ) -> tuple[sql.Release, int, sql.VoteMode, safe.RevisionNumber]:
        release_for_pre_checks = await self.__data.release(
            key=str(release_key), _project=True, _committee=True, _project_release_policy=True
        ).demand(storage.AccessError("Release candidate draft not found", status=404))
        storage.ensure_project_active(release_for_pre_checks.project)
        self.__write.ensure_release_writable(release_for_pre_checks)
        project_key = release_for_pre_checks.safe_project_key
        version_key = release_for_pre_checks.safe_version_key
        revision_number = release_for_pre_checks.safe_latest_revision_number
        if (expected_revision is not None) and (revision_number != expected_revision):
            raise storage.AccessError("A newer revision appeared, please refresh and try again.", status=409)
        revision_for_cas = expected_revision if (expected_revision is not None) else revision_number
        if promote:
            if release_for_pre_checks.project.committee is not None:
                await self.__data.refresh(
                    release_for_pre_checks.project.committee, ["vote_mode", "automatic_vote_resolution"]
                )
            vote_mode = release_for_pre_checks.effective_vote_mode
        else:
            vote_mode = release_for_pre_checks.vote_mode
            if vote_mode is None:
                raise storage.AccessError("The release state has changed, please refresh and try again", status=409)
        if (expected_vote_mode is not None) and (vote_mode != expected_vote_mode):
            raise storage.AccessError("This release's vote mode does not allow that action", status=409)

        # Check for ongoing tasks
        if promote:
            ongoing_tasks = await self.__tasks_ongoing(project_key, version_key, revision_number)
            if ongoing_tasks > 0:
                raise storage.AccessError("All checks must be completed before starting a vote", status=409)
            pending_quarantine = await interaction.pending_quarantine_count(
                release_for_pre_checks.key, caller_data=self.__data
            )
            if pending_quarantine > 0:
                raise storage.AccessError(
                    interaction.PENDING_QUARANTINE_VOTE_BLOCK_MESSAGE,
                    status=409,
                )

        # Verify that it's in the correct phase
        expected_phase = sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT
        if not promote:
            expected_phase = sql.ReleasePhase.RELEASE_CANDIDATE
        if release_for_pre_checks.phase != expected_phase:
            if promote:
                raise storage.AccessError("This release is not in the candidate draft phase", status=409)
            raise storage.AccessError("The release state has changed, please refresh and try again", status=409)

        if await interaction.has_blocker_checks(release_for_pre_checks, revision_number, caller_data=self.__data):
            raise storage.AccessError(
                "This release candidate draft has blockers. Please fix the blockers before starting a vote.",
                status=409,
            )

        # Check that there is at least one file in the draft
        if promote:
            file_count = await util.number_of_release_files(release_for_pre_checks)
            if file_count == 0:
                raise storage.AccessError("This candidate draft is empty, containing no files", status=400)

            required_groups = await self.__required_concern_groups(release_for_pre_checks)
            missing_groups = [g for g in required_groups if (g.checker not in acknowledged_concerns)]
            if missing_groups:
                raise storage.AccessError(
                    f"{util.CONCERN_ACKNOWLEDGEMENT_MESSAGE}: {','.join(g.checker for g in missing_groups)}",
                    status=409,
                )

        # Promote it to RELEASE_CANDIDATE
        via = sql.validate_instrumented_attribute
        vote_seq = await self.__vote_seq_allocate(release_for_pre_checks.key)
        now = datetime.datetime.now(datetime.UTC)
        release_activity_at = via(sql.Release.activity_at)
        activity_at_value = sqlalchemy.case(
            (release_activity_at > now, release_activity_at),
            else_=now,
        )
        notice_key_value = sqlalchemy.case(
            (release_activity_at > now, via(sql.Release.inactivity_notice_key)),
            else_=None,
        )
        values: dict[str, object] = {
            "activity_at": activity_at_value,
            "inactivity_notice_key": notice_key_value,
        }
        if promote or (expected_podling_thread_id is not None):
            values |= {"vote_started": now, "vote_resolved": None, "current_vote_seq": vote_seq}
        if promote:
            values["phase"] = sql.ReleasePhase.RELEASE_CANDIDATE
            values["vote_mode"] = vote_mode
            values["voted_revision_number"] = str(revision_for_cas)
        stmt = sqlmodel.update(sql.Release).where(
            via(sql.Release.key) == release_for_pre_checks.key,
            via(sql.Release.phase) == expected_phase,
            sql.latest_revision_number_query() == str(revision_for_cas),
        )
        if not promote:
            stmt = stmt.where(
                sqlalchemy.or_(
                    via(sql.Release.voted_revision_number).is_(None),
                    via(sql.Release.voted_revision_number) == str(revision_for_cas),
                )
            )
            if expected_podling_thread_id is None:
                stmt = stmt.where(
                    via(sql.Release.podling_thread_id).is_(None),
                    via(sql.Release.current_vote_seq) == release_for_pre_checks.current_vote_seq,
                )
            else:
                stmt = stmt.where(via(sql.Release.podling_thread_id) == expected_podling_thread_id)
        result = await self.__data.execute(stmt.values(**values))
        if not isinstance(result, engine.CursorResult):
            log.error(f"Expected cursor result, got {type(result)}")
            raise storage.AccessError("An error occurred while promoting the release candidate", status=500)
        if result.rowcount != 1:
            raise storage.AccessError("A newer revision appeared, please refresh and try again.", status=409)
        await self.__data.refresh(release_for_pre_checks, attribute_names=list(values))
        return release_for_pre_checks, vote_seq, vote_mode, revision_number

    async def __required_concern_groups(self, release: sql.Release) -> list[util.ConcernGroup]:
        # Avoid a filesystem walk when the DB has no concern rows at all
        check_results = await interaction.checks_for(
            release,
            statuses=(sql.CheckResultStatus.CONCERN, sql.CheckResultStatus.EXCEPTION),
            caller_data=self.__data,
        )
        if not check_results:
            return []
        read = storage.Read(self.__write.authorisation, self.__data)
        ragp = read.as_general_public()
        base_path = paths.release_directory(release)
        all_paths = sorted([path async for path in util.paths_recursive(base_path)])
        info = await ragp.releases.path_info(release, all_paths)
        return util.concern_groups(info)

    async def __vote_seq_allocate(self, release_key: str) -> int:
        upsert_stmt = (
            sqlite.insert(sql.VoteCounter)
            .values(release_key=release_key, last_allocated_number=1)
            .on_conflict_do_update(
                index_elements=["release_key"],
                set_={"last_allocated_number": sqlalchemy.text("last_allocated_number + 1")},
            )
            .returning(sqlalchemy.literal_column("last_allocated_number"))
        )
        result = await self.__data.execute(upsert_stmt)
        return int(result.scalar_one())

    async def start(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        auto_archive: bool = False,
        download_path_suffix: str | None = None,
    ) -> tuple[sql.Release, sql.Project]:
        return await _start_release(
            self.__data,
            self.__write,
            self.__write_as,
            self.__asf_uid,
            project_key,
            version,
            auto_archive,
            expedited=False,
            download_path_suffix=download_path_suffix,
        )

    async def store_file(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        relpath: safe.RelPath,
        source: pathlib.Path,
        expected_revision: safe.RevisionNumber | None,
        source_commit: safe.CommitHash | None = None,
        *,
        github_payload: github.TrustedPublisherPayload | None = None,
        declare_sources: bool = True,
    ) -> sql.Revision | sql.Quarantined:
        validated_path = relpath.as_path()
        description = f"Store via API: {validated_path}"
        source_override: db.Opt[str | None] = db.NOT_SET
        declared = None
        if github_payload is None:
            source_override = await self.__source_override(project_key, version_key, source_commit)
        else:
            # With a token the commit is the workflow's declaration, not an override
            declared = source_commit

        async def modify(path: safe.StatePath, _old_rev: sql.Revision | None) -> None:
            target_path = path / validated_path
            await aiofiles.os.makedirs(target_path.parent, exist_ok=True)
            await aiofiles.os.replace(source, target_path.path)

        result = await self.__write_as.revision.create_revision_with_quarantine(
            project_key,
            version_key,
            self.__asf_uid,
            allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
            description=description,
            modify=modify,
            expected_revision=expected_revision,
            github_payload=github_payload,
            source_commit=declared,
            source_override=source_override,
            declare_sources=declare_sources,
        )
        return await self.__stored_revision(project_key, version_key, result)

    async def __source_override(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        source_commit: safe.CommitHash | None,
    ) -> db.Opt[str | None]:
        # Unlike the upload form, the API doesn't insist on a commit - the compare check's concern is the backstop
        if source_commit is None:
            return db.NOT_SET
        release = await self.__data.release(project_key=str(project_key), version=str(version_key)).demand(
            storage.AccessError("Release not found", status=404)
        )
        # With several repositories the source is declared per archive, so a release level commit is ignored
        if len(release.project.github_repositories) > 1:
            return db.NOT_SET
        return str(source_commit)

    async def upload_file(self, upload_args: api.ReleaseUploadArgs) -> sql.Revision | sql.Quarantined:
        file_bytes = base64.b64decode(upload_args.content, validate=True)
        validated_path = upload_args.relpath.as_path()
        description = f"Upload via API: {validated_path}"
        source_override = await self.__source_override(
            upload_args.project, upload_args.version, upload_args.source_commit
        )

        async def modify(path: safe.StatePath, _old_rev: sql.Revision | None) -> None:
            target_path = path / validated_path
            await aiofiles.os.makedirs(target_path.parent, exist_ok=True)
            async with self.__open_for_replace(target_path.path) as f:
                await f.write(file_bytes)

        result = await self.__write_as.revision.create_revision_with_quarantine(
            upload_args.project,
            upload_args.version,
            self.__asf_uid,
            allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
            description=description,
            modify=modify,
            expected_revision=upload_args.expected_revision,
            source_override=source_override,
        )
        return await self.__stored_revision(upload_args.project, upload_args.version, result)

    async def upload_files(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        files: Sequence[datastructures.FileStorage],
        source_override: db.Opt[str | None] = db.NOT_SET,
    ) -> tuple[str | None, int, bool]:
        """Process and save the uploaded files into a new draft revision."""
        number_of_files = len(files)
        description = f"Upload of {util.plural(number_of_files, 'file')} through web interface"

        async def modify(path: safe.StatePath, _old_rev: sql.Revision | None) -> None:
            for file in files:
                if not file.filename:
                    raise storage.AccessError("No filename provided", status=400)
                # Validate the filename from multipart upload and construct the new path
                target_path = path / str(safe.RelPath(file.filename))
                resolved = await asyncio.to_thread(target_path.path.resolve)
                resolved.relative_to(await asyncio.to_thread(path.path.resolve))
                await aiofiles.os.makedirs(target_path.parent, exist_ok=True)
                await self.__save_file(file, target_path.path)

        try:
            result = await self.__write_as.revision.create_revision_with_quarantine(
                project_key,
                version_key,
                self.__asf_uid,
                allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
                description=description,
                modify=modify,
                source_override=source_override,
            )
        except datatypes.FailedError as e:
            return str(e), len(files), False
        return None, len(files), isinstance(result, sql.Quarantined)

    @contextlib.asynccontextmanager
    async def __open_for_replace(self, target_path: pathlib.Path) -> AsyncIterator[Any]:
        # Unlink first - the target could be a hardlink from a prior revision, locked 0o444.
        if await aiofiles.os.path.isfile(target_path):
            await aiofiles.os.remove(target_path)
        async with aiofiles.open(target_path, "wb") as f:
            yield f

    def __related_files(self, path: pathlib.Path) -> list[pathlib.Path]:
        base_path = path.with_suffix("") if (path.suffix in SPECIAL_SUFFIXES) else path
        parent_dir = base_path.parent
        name_without_ext = base_path.name
        return [
            parent_dir / name_without_ext,
            parent_dir / f"{name_without_ext}.asc",
            parent_dir / f"{name_without_ext}.sha256",
            parent_dir / f"{name_without_ext}.sha512",
        ]

    async def __save_file(self, file: datastructures.FileStorage, target_path: pathlib.Path) -> None:
        async with self.__open_for_replace(target_path) as f:
            while chunk := await asyncio.to_thread(file.stream.read, 8192):
                await f.write(chunk)

    async def __setup_revision(
        self,
        source_files_rel: list[safe.RelPath],
        target_dir_rel: safe.RelPath,
        interim_path: safe.StatePath,
        moved_files_names: list[str],
        skipped_files_names: list[str],
    ) -> None:
        target_path = interim_path / target_dir_rel
        try:
            resolved = await asyncio.to_thread(target_path.path.resolve)
            resolved.relative_to(await asyncio.to_thread(interim_path.path.resolve))
        except ValueError:
            # Path traversal detected
            raise datatypes.FailedError("Paths must be restricted to the release directory")

        if not await aiofiles.os.path.exists(target_path):
            for part in target_path.path.parts:
                # TODO: This .prefix check could include some existing directory segment
                # TODO: The second check probably isn't needed now since this came from a safe RelPath type.
                if util.is_disallowed_dotfile(part):
                    raise datatypes.FailedError("This segment is a disallowed dotfile")
                if ".." in part:
                    raise datatypes.FailedError("Segments must not contain '..'")

            try:
                await aiofiles.os.makedirs(target_path)
            except OSError:
                raise datatypes.FailedError("Failed to create target directory")
        elif not await aiofiles.os.path.isdir(target_path):
            raise datatypes.FailedError("Target path is not a directory")

        for source_file_rel in source_files_rel:
            await self.__setup_revision_item(
                source_file_rel, target_dir_rel, interim_path, moved_files_names, skipped_files_names, target_path
            )

    async def __setup_revision_item(
        self,
        source_file_rel: safe.RelPath,
        target_dir_rel: safe.RelPath,
        interim_path: safe.StatePath,
        moved_files_names: list[str],
        skipped_files_names: list[str],
        target_path: safe.StatePath,
    ) -> None:
        source_path = source_file_rel.as_path()
        target_dir_path = target_dir_rel.as_path()
        if source_path.parent == target_dir_path:
            skipped_files_names.append(source_path.name)
            return

        full_source_item_path: safe.StatePath = interim_path / source_path

        if await aiofiles.os.path.isdir(full_source_item_path):
            if (target_dir_rel == source_file_rel) or target_path.path.resolve().is_relative_to(
                full_source_item_path.path.resolve()
            ):
                raise datatypes.FailedError("Cannot move a directory into itself or a subdirectory of itself")

            final_target_for_item = target_path / source_path.name
            if await aiofiles.os.path.exists(final_target_for_item):
                raise datatypes.FailedError("Target name already exists")

            await aiofiles.os.rename(full_source_item_path, final_target_for_item)
            moved_files_names.append(source_path.name)
        else:
            related_files = self.__related_files(source_path)
            bundle = [f for f in related_files if await aiofiles.os.path.exists(interim_path / f)]
            for f_check in bundle:
                if await aiofiles.os.path.isdir(interim_path / f_check):
                    raise datatypes.FailedError("A related 'file' is actually a directory")

            collisions = [f.name for f in bundle if await aiofiles.os.path.exists(target_path / f.name)]
            if collisions:
                raise datatypes.FailedError("A related file already exists in the target directory")

            for f in bundle:
                await aiofiles.os.rename(interim_path / f, target_path / f.name)
                if f == source_path:
                    moved_files_names.append(f.name)

    async def __stored_revision(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        result: sql.Revision | sql.Quarantined,
    ) -> sql.Revision | sql.Quarantined:
        if isinstance(result, sql.Quarantined):
            return result
        async with db.session() as data:
            release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
                storage.AccessError("Release not found", status=404)
            )
            return await data.revision(
                release_key=release.key,
                number=result.number,
            ).demand(storage.AccessError("Revision not found", status=404))

    async def __tasks_ongoing(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        revision_number: safe.RevisionNumber | None = None,
    ) -> int:
        tasks = sqlmodel.select(sqlalchemy.func.count()).select_from(sql.Task)
        query = tasks.where(
            sql.Task.project_key == str(project_key),
            sql.Task.version_key == str(version_key),
            sql.Task.revision_number
            == (sql.RELEASE_LATEST_REVISION_NUMBER if (revision_number is None) else str(revision_number)),
            sql.validate_instrumented_attribute(sql.Task.status).in_([sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE]),
        )
        result = await self.__data.execute(query)
        return result.scalar_one()


class ReleaseManager(CommitteeParticipant):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsReleaseManager,
        data: db.Session,
        committee_key: str,
    ) -> None:
        super().__init__(write, write_as, data, committee_key)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key

    async def publish_to_svn(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        expected_revision: safe.RevisionNumber,
        download_path_suffix: safe.RelPath | None,
        *,
        publisher_asf_uid: str | None = None,
    ) -> sql.Task:
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            phase=sql.ReleasePhase.RELEASE_PREVIEW,
            _project=True,
            _committee=True,
        ).demand(
            storage.AccessError(
                f"Release preview {project_key!s} {version_key!s} does not exist",
                status=404,
            )
        )
        storage.ensure_project_active(release.project)
        if not isinstance(self, SecurityTeam):
            self.__write.ensure_release_writable(release)
        committee = release.project.committee
        if committee is None:
            raise storage.AccessError("Release has no committee - Invalid state", status=500)
        task_asf_uid = publisher_asf_uid or self.__asf_uid
        try:
            util.svn_publish_target()
            util.svn_publish_internal_url(committee, download_path_suffix)
        except ValueError as exc:
            raise storage.AccessError(f"SVN publish URL is not acceptable: {exc}", status=409) from exc
        await self.__data.begin_immediate()
        try:
            via = sql.validate_instrumented_attribute
            latest_stmt = (
                sqlmodel.select(sql.Revision.number)
                .where(via(sql.Revision.release_key) == release.key)
                .order_by(via(sql.Revision.seq).desc())
                .limit(1)
            )
            latest_revision_number = (await self.__data.execute(latest_stmt)).scalar_one_or_none()
            if latest_revision_number is None:
                raise storage.AccessError("Release has no revisions - Invalid state", status=500)
            if latest_revision_number != str(expected_revision):
                raise storage.AccessError("A newer revision appeared, please refresh and try again.", status=409)
            existing_in_flight = await interaction.release_in_flight_svn_publish_task(
                project_key, version_key, expected_revision, caller_data=self.__data
            )
            if existing_in_flight is not None:
                raise storage.AccessError(
                    "An SVN publish task is already queued or running for this revision", status=409
                )
            existing_completed_any_target = await interaction.release_completed_svn_publish_task_for_revision(
                project_key, version_key, expected_revision, caller_data=self.__data
            )
            if existing_completed_any_target is not None:
                raise storage.AccessError("An SVN publish task already completed for this revision", status=409)
            task = sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.SVN_PUBLISH,
                task_args=args.SvnPublish(
                    asf_uid=task_asf_uid,
                    project_key=project_key,
                    version_key=version_key,
                    revision_number=expected_revision,
                    download_path_suffix=download_path_suffix,
                    vote_thread_url=release.vote_thread_url,
                ).model_dump(),
                asf_uid=task_asf_uid,
                project_key=str(project_key),
                version_key=str(version_key),
                revision_number=str(expected_revision),
            )
            # Lock the chosen suffix onto the release so the catalogue and the
            # announcement email read back exactly what we published to
            release.download_path_suffix = str(download_path_suffix) if download_path_suffix is not None else ""
            self.__data.add(release)
            self.__data.add(task)
            await self.__data.flush()
            await self.__data.refresh(release, attribute_names=["_latest_revision_number"])
            await self.__data.commit()
        except storage.AccessError:
            await self.__data.rollback()
            raise
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=task_asf_uid,
            project_key=str(project_key),
            version_key=str(version_key),
            revision_number=str(expected_revision),
        )
        return task

    async def publish_to_svn_execute(self, task_args: args.SvnPublish) -> results.SvnPublish:
        release = await self.__data.release(
            project_key=str(task_args.project_key),
            version=str(task_args.version_key),
            phase=sql.ReleasePhase.RELEASE_PREVIEW,
            _project=True,
            _committee=True,
        ).demand(datatypes.FailedError("Release preview not found for publish"))
        storage.ensure_project_active(release.project)
        committee = release.project.committee
        if committee is None:
            raise datatypes.FailedError("Release has no committee - Invalid state")
        self.__validate_publication_revision(release, task_args.revision_number)
        catalogued = self.__data.artifact(project_key=release.project_key, version=release.version)
        if await catalogued.limit(1).get() is not None:
            raise datatypes.FailedError("This version is already in the release catalog")
        try:
            internal_url = util.svn_publish_internal_url(committee, task_args.download_path_suffix)
        except ValueError as exc:
            raise datatypes.FailedError(f"SVN publish URL is not acceptable: {exc}") from exc
        preview_path = paths.release_directory(release)
        vote_line = f"Vote thread: {task_args.vote_thread_url}\n" if task_args.vote_thread_url else ""
        log_message = (
            f"Publish {task_args.project_key!s}-{task_args.version_key!s}\n\n"
            f"Committee: {committee.key}\n"
            f"Project: {task_args.project_key!s}\n"
            f"Version: {task_args.version_key!s}\n"
            f"Revision: {task_args.revision_number!s}\n"
            f"{vote_line}"
            "Tool: ATR\n"
            f"Released by {task_args.asf_uid} via ATR"
        )

        await self.__remove_existing_publication_files(committee, preview_path, internal_url, task_args.asf_uid)
        try:
            revision = await svn.publish_release(preview_path.path, internal_url, task_args.asf_uid, log_message)
        except svn.CommandExecutionError as exc:
            log.error(f"SVN publish failed: {exc.output}")
            if "E160020" not in exc.output:
                raise datatypes.FailedError(svn.error_message(exc)) from None
            healed = await self.__already_published_result(
                internal_url,
                task_args.asf_uid,
                log_message,
            )
            if healed is not None:
                await self.__record_publication(release, committee, preview_path, task_args, healed.svn_revision)
                return healed
            raise datatypes.FailedError("Release file already exists in SVN") from None
        if revision is None:
            raise datatypes.FailedError("SVN publish did not return a Committed revision line")
        await self.__record_publication(release, committee, preview_path, task_args, revision)
        return results.SvnPublish(
            kind="svn_publish",
            svn_revision=revision,
            message=f"Published to SVN as r{revision}",
        )

    async def __already_published_result(
        self,
        internal_url: str,
        asf_uid: str,
        log_message: str,
    ) -> results.SvnPublish | None:
        try:
            info = await svn.SvnInfo.from_url(internal_url)
            matches = await svn.publish_revision_matches(info, asf_uid, log_message)
        except Exception:
            return None
        if not matches:
            return None
        revision = info.last_changed_rev_number
        return results.SvnPublish(
            kind="svn_publish",
            svn_revision=revision,
            message=f"Already published to SVN as r{revision}",
        )

    async def __record_publication(
        self,
        release: sql.Release,
        committee: sql.Committee,
        preview_path: safe.StatePath,
        task_args: args.SvnPublish,
        svn_revision: int,
    ) -> None:
        # The files are in SVN by now, so a failure here must not fail the publish. The announce
        # writes the rows itself when it finds none
        await self.__data.begin_immediate()
        try:
            await record_published_artifacts(
                self.__data,
                release,
                committee,
                preview_path,
                task_args.revision_number,
                svn_revision,
                task_args.download_path_suffix,
                datetime.datetime.now(datetime.UTC),
            )
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            log.exception(f"Could not record the artifacts published for {release.key} in r{svn_revision}")

    async def __remove_existing_publication_files(
        self,
        committee: sql.Committee,
        preview_path: safe.StatePath,
        internal_url: str,
        asf_uid: str,
    ) -> None:
        if not (config.is_test_mode() and (committee.key == "test")):
            return
        if config.svn_publish_kind() is not config.SvnPublishKind.LOCAL_REPOSITORY:
            return
        try:
            existing = set(await svn.list_files(internal_url))
        except svn.CommandExecutionError:
            return
        conflicts = [
            str(rel_path) async for rel_path in util.paths_recursive(preview_path) if str(rel_path) in existing
        ]
        if not conflicts:
            return
        await svn.remove_files(
            internal_url,
            conflicts,
            asf_uid,
            "Remove previously published files before republishing\n\nTool: ATR",
        )

    def __validate_publication_revision(self, release: sql.Release, revision: safe.RevisionNumber) -> None:
        if release.safe_latest_revision_number != revision:
            raise datatypes.FailedError("A newer revision appeared after queuing this publish task")
        if (release.voted_revision_number is not None) and (release.voted_revision_number != str(revision)):
            raise datatypes.FailedError("The ATR revision to publish differs from the voted ATR revision")


class CommitteeMember(ReleaseManager):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsCommitteeMember,
        data: db.Session,
        committee_key: str,
    ) -> None:
        super().__init__(write, write_as, data, committee_key)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid

    async def archive(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
    ) -> None:
        """Archive a published release.

        The write lock is taken before the release is checked, so two archivals of
        the same release can't both go ahead.
        """
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release = await self.__data.release(
                project_key=str(project_key),
                version=str(version_key),
                _committee=True,
            ).get()
            if release is None:
                raise storage.AccessError(f"Release {project_key!s} {version_key!s} not found", status=404)
            if release.phase != sql.ReleasePhase.RELEASE:
                raise storage.AccessError(
                    f"Release {project_key!s} {version_key!s} is not in the release phase", status=409
                )
            if release.is_archived:
                raise storage.AccessError(f"Release {project_key!s} {version_key!s} is already archived.", status=409)
            error = await archive_release_core(
                self.__data,
                self.__write_as,
                self.__asf_uid,
                project_key,
                version_key,
                release,
                sql.ArchiveSource.MANUAL,
            )
            if error is not None:
                raise storage.AccessError(error, status=409)
        except Exception:
            await self.__data.rollback()
            raise

    async def start_expedited(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        auto_archive: bool = False,
        download_path_suffix: str | None = None,
    ) -> tuple[sql.Release, sql.Project]:
        return await _start_release(
            self.__data,
            self.__write,
            self.__write_as,
            self.__asf_uid,
            project_key,
            version,
            auto_archive,
            expedited=True,
            download_path_suffix=download_path_suffix,
        )


class SecurityTeam(ReleaseManager): ...


class FoundationAdmin(FoundationCommitter):
    BLOCKING_QUARANTINE_STATUSES: Final[frozenset[sql.QuarantineStatus]] = frozenset(
        {sql.QuarantineStatus.STAGING, sql.QuarantineStatus.PENDING}
    )

    ELIGIBLE_PHASES: Final[frozenset[sql.ReleasePhase]] = frozenset(
        {
            sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
            sql.ReleasePhase.RELEASE_CANDIDATE,
        }
    )

    BLOCKING_TASK_STATUSES: Final[frozenset[sql.TaskStatus]] = frozenset({sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE})

    def __init__(self, write: storage.Write, write_as: storage.WriteAsFoundationAdmin, data: db.Session) -> None:
        super().__init__(write, write_as, data)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid

    async def archive(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        when: datetime.datetime | None = None,
    ) -> str | None:
        """Archive an announced release as the system.

        Used by the dist watcher when a release directory leaves the dist area, and when
        filing a release whose files had already left, which passes the date they left.
        """
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            _committee=True,
        ).get()
        if release is None:
            return f"Release {project_key!s} {version_key!s} not found"
        return await archive_release_core(
            self.__data,
            self.__write_as,
            self.__asf_uid,
            project_key,
            version_key,
            release,
            sql.ArchiveSource.DIST_WATCHER,
            when,
        )

    async def catalogue_release(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        released: datetime.datetime,
        artifacts: Sequence[ArtifactInput],
    ) -> str | None:
        """Catalogue a release found published in the dist area.

        Records a release ATR didn't itself publish, so the artifacts are left
        unmanaged. The project must already exist. A version still held as current is
        left alone; one we'd archived and now see back in dist is restored, with its
        files refreshed to the ones this commit carries.
        """
        project = await self.__data.project(key=str(project_key)).get()
        if project is None:
            return f"Project {project_key!s} not found"
        release_key = f"{project.key}-{version!s}"
        existing = await self.__data.release(project_key=project.key, version=str(version)).get()
        if (existing is not None) and existing.is_archived:
            # Archived when its files left the dist area, now seen back: restore it
            return await self.__restore_catalogued_release(existing, released, artifacts)
        if existing is not None:
            # Already catalogued and still current - nothing to reconcile
            return None

        try:
            cycle_name = cycles.cycle_name_for_version(project, str(version))
        except ValueError:
            cycle_name = _CATALOGUE_DEFAULT_CYCLE
        cycle_key = f"{project.key}-{cycle_name}"
        try:
            if not await self.__data.project_cycle(cycle_key=cycle_key).get():
                self.__data.add(
                    sql.ProjectCycle(cycle_key=cycle_key, cycle=cycle_name, project_key=project.key, lts=False)
                )

            self.__data.add(
                sql.Release(
                    key=release_key,
                    phase=sql.ReleasePhase.RELEASE,
                    created=released,
                    released=released,
                    project_key=project.key,
                    cycle_key=cycle_key,
                    version=str(version),
                )
            )
            # Nothing relates LifecycleEvent to Release, so there's no
            # dependency to order these inserts by. The release row has to save
            # before the event's foreign key is checked
            await self.__data.flush()
            # effective is the commit date we observed, but published stays at the
            # default now - that's when we recorded it, not a backdated claim
            self.__data.add(
                sql.LifecycleEvent(
                    project_key=project.key,
                    cycle_key=cycle_key,
                    version_key=release_key,
                    event=sql.LifecycleEventType.RELEASE,
                    effective=released,
                )
            )
            self.__add_catalogued_artifacts(release_key, project.key, str(version), artifacts, released)
            # A newly catalogued release adds a page to the static site.
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, project.key)
            await self.__data.commit()
        except Exception:
            # The caller catalogues each release in turn on one session, so a failure
            # here has to leave it clean enough for the next release to use
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version=str(version),
            cycle_key=cycle_key,
            artifacts=len(artifacts),
        )
        log.info(f"Catalogued dist release {release_key} with {util.plural(len(artifacts), 'artifact')}")
        return None

    def __add_catalogued_artifacts(
        self,
        release_key: str,
        project_key: str,
        version: str,
        artifacts: Sequence[ArtifactInput],
        dated: datetime.datetime,
    ) -> None:
        # The unmanaged artifact rows for a dist-catalogued release, shared by the first
        # catalogue and by a later restore that swaps them for the files it now sees
        for artifact in artifacts:
            self.__data.add(
                sql.Artifact(
                    project_key=project_key,
                    version=version,
                    release_key=release_key,
                    artifact_path=artifact.artifact_path,
                    classification=artifact.classification,
                    signature_path=artifact.signature_path,
                    checksum_path=artifact.checksum_path,
                    sbom_path=artifact.sbom_path,
                    svn_revision=artifact.svn_revision,
                    svn_committer=artifact.svn_committer,
                    download_path_suffix=artifact.download_path_suffix,
                    managed=False,
                    dated=dated,
                )
            )

    async def __restore_catalogued_release(
        self,
        release: sql.Release,
        released: datetime.datetime,
        artifacts: Sequence[ArtifactInput],
    ) -> str | None:
        # We archived this version when its files left the dist area, and now they're
        # back under the same version - a release briefly pulled and restored, or re-cut
        # in place. Clear the archive stamp, swap in the files this commit carries, and
        # retract the archive event rather than deleting it, since the lifecycle trail is
        # append-only - the same reversal revert_failed_archive makes. The files come back
        # unmanaged on purpose: only a non-ATR SVN commit reaches here, so ATR no longer
        # vouches for them and the managed guarantee is dropped rather than kept.
        release_key = release.key
        via = sql.validate_instrumented_attribute
        try:
            prior_event_id = (
                await self.__data.execute(
                    sqlmodel.select(via(sql.LifecycleEvent.id))
                    .where(
                        via(sql.LifecycleEvent.version_key) == release_key,
                        via(sql.LifecycleEvent.event) == sql.LifecycleEventType.ARCHIVE,
                    )
                    .order_by(via(sql.LifecycleEvent.published).desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            release.is_archived = False
            release.archived = None
            release.archive_source = None
            await self.__data.execute(sqlmodel.delete(sql.Artifact).where(via(sql.Artifact.release_key) == release_key))
            await self.__data.flush()
            self.__add_catalogued_artifacts(release_key, release.project_key, release.version, artifacts, released)
            if prior_event_id is not None:
                self.__data.add(
                    sql.LifecycleEvent.withdrawing(
                        prior_event_id,
                        project_key=release.project_key,
                        cycle_key=release.cycle_key,
                        version_key=release_key,
                        when=datetime.datetime.now(datetime.UTC),
                    )
                )
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, release.project_key)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            restored_release=release_key,
            artifacts=len(artifacts),
        )
        log.info(f"Restored dist release {release_key} with {util.plural(len(artifacts), 'artifact')}")
        return None

    async def delete(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
    ) -> str | None:
        release = await self.__data.release(project_key=str(project_key), version=str(version), _committee=True).demand(
            storage.AccessError(f"Release '{project_key!s} {version!s}' not found.", status=404)
        )
        storage.ensure_project_active(release.project)
        return await self.__delete_body(release, project_key, version)

    async def delete_inactive(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        dry_run: bool = False,
    ) -> str | None:
        error = await self.__check_eligibility(project_key, version)
        if error is not None:
            return error
        if dry_run:
            return None
        await self.__data.begin_immediate()
        self.__data.expire_all()
        final_error = await self.__check_eligibility(project_key, version)
        if final_error is not None:
            await self.__data.rollback()
            return final_error
        return await self.delete(project_key, version)

    async def extend_catalogued(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        dated: datetime.datetime,
        artifacts: Sequence[ArtifactInput],
        was_removed: Callable[[str, str], bool],
    ) -> str | None:
        release_key = f"{project_key!s}-{version!s}"
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release = await self.__data.release(key=release_key, phase=sql.ReleasePhase.RELEASE).get()
            if (release is None) or release.is_archived:
                await self.__data.rollback()
                return f"Release {release_key} is not current in the catalogue"
            rows = await self.__data.artifact(release_key=release_key, _unannounced=True).all()
            recorded = {row.artifact_path: row for row in rows}
            new = [artifact for artifact in artifacts if artifact.artifact_path not in recorded]
            moved = [
                (recorded[artifact.artifact_path], artifact)
                for artifact in artifacts
                if self.__has_moved(recorded.get(artifact.artifact_path), artifact, was_removed)
            ]
            if not (new or moved):
                await self.__data.rollback()
                return None
            if any(row.managed for row in rows):
                await self.__data.rollback()
                return f"Release {release_key} was published through ATR"
            for row, artifact in moved:
                row.download_path_suffix = artifact.download_path_suffix
                row.signature_path = artifact.signature_path or row.signature_path
                row.checksum_path = artifact.checksum_path or row.checksum_path
                row.sbom_path = artifact.sbom_path or row.sbom_path
            self.__add_catalogued_artifacts(release_key, release.project_key, release.version, new, dated)
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, release.project_key)
            await self.__write_as.checks.dist_queue(project_key, version)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version=str(version),
            added=[artifact.artifact_path for artifact in new],
            moved=[artifact.artifact_path for _row, artifact in moved],
        )
        return None

    def __has_moved(
        self, row: sql.Artifact | None, artifact: ArtifactInput, was_removed: Callable[[str, str], bool]
    ) -> bool:
        if (row is None) or (row.download_path_suffix in (None, artifact.download_path_suffix)):
            return False
        return was_removed(row.download_path_suffix, row.artifact_path)

    async def finalise_published_release(self, task_args: args.ReleaseFinalise) -> results.ReleaseFinalise:
        release = await self.__data.release(
            project_key=str(task_args.project_key),
            version=str(task_args.version_key),
            phase=sql.ReleasePhase.RELEASE,
            _project=True,
            _committee=True,
        ).demand(datatypes.FailedError("Released release not found for finalisation"))
        committee = release.project.committee
        if committee is None:
            raise datatypes.FailedError("Release has no committee - Invalid state")
        version_dir = paths.get_unfinished_dir() / task_args.project_key / task_args.version_key
        tombstone_dir = paths.get_unfinished_tombstone_for(task_args.project_key, task_args.version_key)
        version_state = await self.__directory_state(version_dir)
        if version_state is False:
            raise datatypes.FailedError("The unfinished release path is not a directory")
        version_dir_present = version_state is True
        if version_dir_present:
            revision_dir = version_dir / task_args.revision_number
            if not await aiofiles.os.path.isdir(revision_dir):
                raise datatypes.FailedError("The published revision is no longer in the unfinished directory")
            await self.__verify_publication_export(committee, task_args, revision_dir)
        audit_events = await self.__release_audit_log(task_args)
        await self.__remove_derived_directories(task_args)
        await self.__remove_release_directory(version_dir, tombstone_dir, version_dir_present, task_args)
        self.__write_as.append_to_audit_log(
            asf_uid=task_args.asf_uid,
            project_key=str(task_args.project_key),
            version_key=str(task_args.version_key),
            revision_number=str(task_args.revision_number),
            svn_revision=task_args.svn_revision,
            audit_events=audit_events,
        )
        message = (
            f"Verified the SVN publication and removed the local files for {release.key}"
            if version_dir_present
            else f"The local files for {release.key} were already removed"
        )
        return results.ReleaseFinalise(
            kind="release_finalise",
            audit_events=audit_events,
            message=message,
        )

    async def unpublish_from_svn_execute(self, task_args: args.SvnUnpublish) -> results.SvnUnpublish:
        # The removal is the inverse of the publish - take out the files ATR recorded.
        publish_url = config.get().SVN_PUBLISH_URL
        if not publish_url:
            # The publish target went away between queuing and running, so fail
            # cleanly rather than let the URL builder raise a bare ValueError.
            raise datatypes.FailedError("SVN_PUBLISH_URL is not configured")
        release = await self.__data.release(
            project_key=str(task_args.project_key),
            version=str(task_args.version_key),
            _committee=True,
            _project_release_policy=True,
        ).demand(datatypes.FailedError("Release not found for removal"))
        committee = release.committee
        if committee is None:
            raise datatypes.FailedError("Release has no committee - Invalid state")

        # Where ATR published: the release's own suffix if it locked one, else the project policy
        # default (an empty suffix is the committee root on purpose). Resolved the same way publish
        # resolves it, so we look where the files actually went rather than at a raw null.
        effective_suffix = await construct.effective_download_path_suffix(release)
        release_dir = str(paths.committee_dist_relpath(committee, effective_suffix))
        root_url = publish_url.rstrip("/")
        pairs, exact, alternatives = await self.__removal_wanted(task_args, release_dir)
        if not pairs:
            return results.SvnUnpublish(
                kind="svn_unpublish", svn_revision=None, message=f"No published files recorded for {release.key}"
            )
        # Pin the listing and the removal to one revision. If the dist area moves under us
        # between the two, svnmucc rejects the whole rm out of date rather than deleting
        # against a tree we never looked at.
        base_revision = await self.__dist_base_revision(root_url)
        if base_revision is None:
            return results.SvnUnpublish(
                kind="svn_unpublish", svn_revision=None, message=f"{release.key} was already absent from dist"
            )
        rel_paths, leftover = await self.__plan_removals(
            root_url, release.version, pairs, exact, alternatives, base_revision
        )
        if not rel_paths:
            return results.SvnUnpublish(
                kind="svn_unpublish", svn_revision=None, message=f"{release.key} was already absent from dist"
            )

        log_message = (
            f"Unpublish {task_args.project_key!s}-{task_args.version_key!s}\n\n"
            f"Committee: {committee.key}\n"
            "Tool: ATR\n"
            f"Archived by {task_args.asf_uid} via ATR"
        )
        try:
            output = await svn.remove_files(
                root_url, rel_paths, task_args.asf_uid, log_message, base_revision=base_revision
            )
        except svn.CommandExecutionError as exc:
            raise _unpublish_svn_error(exc, "removal failed") from None
        revision = svn.parse_svnmucc_revision(output)
        self.__write_as.append_to_audit_log(
            asf_uid=task_args.asf_uid,
            project_key=str(task_args.project_key),
            version=str(task_args.version_key),
            svn_revision=revision,
        )
        landed = f" as r{revision}" if revision is not None else ""
        return results.SvnUnpublish(
            kind="svn_unpublish",
            svn_revision=revision,
            message=f"Removed {len(rel_paths)} file(s) for {release.key} from SVN{landed}",
            leftover=leftover,
        )

    async def revert_failed_archive(self, project_key: safe.ProjectKey, version_key: safe.VersionKey) -> None:
        # The SVN removal for this archival failed terminally. svnmucc is atomic, so the files
        # are still in dist - the record says archived but the reality is current. Put the
        # release back to current so the two agree, and retract the archive event rather than
        # deleting it, since the lifecycle trail is append-only.
        release = await self.__data.release(project_key=str(project_key), version=str(version_key)).get()
        if (release is None) or (not release.is_archived):
            return
        via = sql.validate_instrumented_attribute
        prior_event_id = (
            await self.__data.execute(
                sqlmodel.select(via(sql.LifecycleEvent.id))
                .where(
                    via(sql.LifecycleEvent.version_key) == release.key,
                    via(sql.LifecycleEvent.event) == sql.LifecycleEventType.ARCHIVE,
                )
                .order_by(via(sql.LifecycleEvent.published).desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        release.is_archived = False
        release.archived = None
        release.archive_source = None
        if prior_event_id is not None:
            self.__data.add(
                sql.LifecycleEvent.withdrawing(
                    prior_event_id,
                    project_key=release.project_key,
                    cycle_key=release.cycle_key,
                    version_key=release.key,
                    when=datetime.datetime.now(datetime.UTC),
                )
            )
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            reverted_failed_archive=release.key,
        )

    async def __removal_wanted(
        self, task_args: args.SvnUnpublish, release_dir: str
    ) -> tuple[list[tuple[str, set[str]]], bool, bool]:
        # Use the attestable manifest - the full list of files ATR published - and fall back
        # to the recorded artifact rows for a release that has none (one catalogued or
        # imported, never published through ATR). exact says whether the set is complete: a
        # manifest is, the fallback isn't (it omits non-artifact files like a README), so a
        # fallback removal can leave files behind that the caller flags for cleanup.
        # alternatives says the directories are candidates for one location, tried newest first
        # (the manifest case), rather than distinct directories each holding their own files.
        artifacts = await self.__data.artifact(
            project_key=str(task_args.project_key), version=str(task_args.version_key)
        ).all()
        artifact_dirs = sorted({suffix for artifact in artifacts if (suffix := artifact.download_path_suffix)})
        revision_number = await attestable.latest_revision_number(task_args.project_key, task_args.version_key)
        if revision_number is not None:
            manifest = await attestable.load(task_args.project_key, task_args.version_key, revision_number)
            if manifest is not None:
                # Where the artifact rows say the files sit
                # Project policy path (release_dir) as a fallback for releases moved by hand in alpha
                # dist directly.
                names = set(manifest.paths.keys())
                ordered: list[str] = []
                for directory in [*artifact_dirs, release_dir]:
                    if directory not in ordered:
                        ordered.append(directory)
                return [(directory, names) for directory in ordered], True, True
        wanted: dict[str, set[str]] = {}
        for artifact in artifacts:
            directory = artifact.download_path_suffix or release_dir
            for name in (artifact.artifact_path, artifact.signature_path, artifact.checksum_path, artifact.sbom_path):
                if name:
                    wanted.setdefault(directory, set()).add(name)
            wanted[directory].update(f"{artifact.artifact_path}.{suffix}" for suffix in analysis.METADATA_SUFFIXES)
        return list(wanted.items()), False, False

    async def __dist_base_revision(self, root_url: str) -> int | None:
        # The revision the removal plans against - the dist area's current head. None means
        # the whole area is already gone, so there's nothing to unpublish.
        try:
            info = await svn.SvnInfo.from_url(root_url)
        except svn.CommandExecutionError as exc:
            if svn.path_missing_error(exc):
                return None
            raise _unpublish_svn_error(exc, "base revision lookup failed") from None
        return info.revision_number

    async def __plan_removals(
        self,
        root_url: str,
        version: str,
        pairs: list[tuple[str, set[str]]],
        exact: bool,
        alternatives: bool,
        base_revision: int,
    ) -> tuple[list[str], list[str]]:
        # Keep only what's still in the dist area, so a re-run or a partial earlier removal is
        # idempotent: svnmucc is atomic and would fail the whole commit on an already-gone path.
        rel_paths: list[str] = []
        leftover: list[str] = []
        for directory, names in pairs:
            # Recursive listing finds the files wherever the release put them, nested or
            # not. A directory that holds nothing but our files - a version directory the
            # release owns outright - comes out whole. A shared directory (the committee root, or
            # a flat category dir like plugins/) may hold other releases, so there we only take
            # our own files. The non-empty guard stops an empty listing removing a phantom path.
            present = await self.__list_present(f"{root_url}/{directory}", base_revision)
            if present is None:
                continue
            # Distinct directories can nest (a version dir and its python/ subdir), and the
            # listing here includes the subdir's files. Those are recorded too, so they neither
            # keep a version dir from coming out whole nor count as its leftovers.
            covered = set(names)
            if (not alternatives) and (version in directory):
                covered.update(
                    f"{other.removeprefix(f'{directory}/')}/{name}"
                    for other, other_names in pairs
                    if other.startswith(f"{directory}/")
                    for name in other_names
                )
            found: list[str] = []
            if present and (present <= covered):
                found.append(directory)
            else:
                found.extend(f"{directory}/{name}" for name in sorted(names) if name in present)
                # Files a fallback removal missed are worth flagging only in the release's own
                # directory - one carrying its version. A shared category dir (plugins/, providers/)
                # holds siblings, not our leftovers, so we say nothing there.
                if (not exact) and (version in directory):
                    leftover.extend(f"{directory}/{other}" for other in sorted(present - covered))
            if found:
                rel_paths.extend(found)
                # When the directories are candidates for one location the files sit in the first
                # that has them; stop, so a stale duplicate elsewhere is left alone.
                if alternatives:
                    break
        # Drop paths a whole-directory rm already takes, and report nested leftovers once.
        kept = [path for path in rel_paths if not any(path.startswith(f"{other}/") for other in rel_paths)]
        return sorted(kept), sorted(set(leftover))

    async def __list_present(self, url: str, revision: int) -> set[str] | None:
        # None means the path simply isn't there - already gone, so nothing to remove. Any
        # other error is no proof the path has gone, so it stays a failure. Listing is pinned
        # to the removal's baseline revision, so the plan and the svnmucc rm see one tree.
        try:
            return set(await svn.list_files(url, revision))
        except svn.CommandExecutionError as exc:
            if svn.path_missing_error(exc):
                return None
            raise _unpublish_svn_error(exc, "listing failed") from None

    async def notify_archived(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        archived: datetime.datetime,
    ) -> str | None:
        """Tell the releases list about a release the watcher saw leave the dist area.

        Queues the notification whether or not the archival was recorded, since it
        depends only on having seen the removal. The caller filters out releases
        already archived, so a given archival never double-notifies.
        """
        project = await self.__data.project(key=str(project_key), _committee=True).get()
        if project is None:
            return f"Project {project_key!s} not found"
        if project.committee is None:
            return f"Project {project_key!s} has no committee"
        notification = construct.release_archival_notification(project.committee, project, str(version), archived)
        self.__data.add(
            sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.MESSAGE_SEND,
                task_args=notification.as_task_args(),
                asf_uid=self.__asf_uid,
                project_key=str(project_key),
                version_key=str(version),
            )
        )
        await self.__data.commit()
        return None

    async def notify_seen(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        released: datetime.datetime,
        superseded_draft: bool = False,
    ) -> str | None:
        """Tell the releases list about a release seen published in the dist area.

        Queues the notification whether or not the release was catalogued, since
        it depends only on having seen it. The caller filters out releases ATR
        already knows about, so an ATR release never double-notifies.
        """
        project = await self.__data.project(key=str(project_key), _committee=True).get()
        if project is None:
            return f"Project {project_key!s} not found"
        if project.committee is None:
            return f"Project {project_key!s} has no committee"
        notification = construct.release_notification(
            project.committee, project, str(version), released, detected=True, superseded_draft=superseded_draft
        )
        self.__data.add(
            sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.MESSAGE_SEND,
                task_args=notification.as_task_args(),
                asf_uid=self.__asf_uid,
                project_key=str(project_key),
                version_key=str(version),
            )
        )
        await self.__data.commit()
        return None

    async def supersede_draft(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        author_asf_uid: str | None,
    ) -> str | None:
        """Discard an in-progress draft overtaken by an external dist publish.

        ATR still held an unfinished draft of a version that has now shown up
        published in the dist area, so the draft can't be finished. We remove it
        with the usual teardown and, where we know who was working on it, tell
        them - leaving the version clear for the published release to be
        catalogued over the top.
        """
        error = await self.delete(project_key, version)
        if error is not None:
            return error
        if author_asf_uid is not None:
            message = (
                f"Release {project_key!s} {version!s} was published to the distribution area outside ATR, "
                "so your in-progress draft has been removed."
            )
            insert_stmt = sql.notification_insert(author_asf_uid, message, sql.NotificationLevel.WARNING)
            await self.__data.execute(insert_stmt)
            await self.__data.commit()
        # The system did the wipe, so it's the actor; the draft's author is only
        # the notification recipient, recorded as its own field
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version=str(version),
            notified_asf_uid=author_asf_uid,
        )
        return None

    async def warn_unmanaged(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
        released: datetime.datetime,
    ) -> str | None:
        """Warn the PMC when a project whose last release went through ATR gets one that didn't.

        A project that isn't using ATR gets the releases list notification and nothing
        more. When the release before this one went through ATR, a release appearing in
        dist without it is worth a direct warning - it has had no checks and no vote, and
        may not be the PMC's doing at all. A project that carries on releasing outside ATR
        is warned once, not for every release. Returns None both when the warning is
        queued and when there's nothing to warn about.
        """
        project = await self.__data.project(key=str(project_key), _committee=True).get()
        if project is None:
            return f"Project {project_key!s} not found"
        if project.committee is None:
            return f"Project {project_key!s} has no committee"
        if not await interaction.previous_release_was_managed(self.__data, str(project_key), str(version), released):
            return None
        warning = construct.unmanaged_release_warning(project.committee, project, str(version), released)
        self.__data.add(
            sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.MESSAGE_SEND,
                task_args=warning.as_task_args(),
                asf_uid=self.__asf_uid,
                project_key=str(project_key),
                version_key=str(version),
            )
        )
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version=str(version),
            warned="unmanaged release",
        )
        return None

    async def __delete_body(
        self,
        release: sql.Release,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
    ) -> str | None:
        release_dirs = [
            paths.release_directory_base(release),
            paths.get_attestable_dir() / str(project_key) / str(version),
            paths.get_archives_dir() / str(project_key) / str(version),
            paths.get_quarantined_dir() / str(project_key) / str(version),
        ]
        if release.phase == sql.ReleasePhase.RELEASE:
            release_dirs.append(paths.get_unfinished_dir() / str(project_key) / str(version))
            release_dirs.append(paths.get_embargoed_dir() / str(project_key) / str(version))
            release_dirs.append(paths.get_unfinished_tombstone_for(project_key, version))

        # Delete from the database using bulk SQL DELETE for efficiency
        log.info(f"Deleting database records for release: {project_key!s} {version!s}")

        # Bulk delete tasks
        # These is no cascade, so we must delete explicitly
        via = sql.validate_instrumented_attribute
        task_delete_stmt = sqlmodel.delete(sql.Task).where(
            via(sql.Task.project_key) == release.project.key,
            via(sql.Task.version_key) == release.version,
        )
        task_result = await self.__data.execute(task_delete_stmt)
        task_count = task_result.rowcount if isinstance(task_result, engine.CursorResult) else 0
        log.debug(f"Deleted {util.plural(task_count, 'task')} for {project_key!s} {version!s}")

        release_key = release.key

        # These deletes would also be performed by database cascade
        # We do them here before the commit instead to be explicit
        rfs_delete_stmt = sqlmodel.delete(sql.ReleaseFileState).where(
            via(sql.ReleaseFileState.release_key) == release_key,
        )
        rfs_result = await self.__data.execute(rfs_delete_stmt)
        rfs_count = rfs_result.rowcount if isinstance(rfs_result, engine.CursorResult) else 0
        log.debug(f"Deleted {util.plural(rfs_count, 'file state row')} for {project_key!s} {version!s}")

        await self.__data.delete(release)
        log.info(f"Deleted release record: {project_key!s} {version!s}")

        # In test mode, delete the counter for test committee releases
        # This allows revision numbers to be reused in testing
        committee = release.project.committee
        is_test_release = config.is_test_mode() and (committee is not None) and (committee.key == "test")
        if is_test_release:
            counter_delete_stmt = sqlmodel.delete(sql.RevisionCounter).where(
                via(sql.RevisionCounter.release_key) == release_key
            )
            await self.__data.execute(counter_delete_stmt)
            vote_counter_delete_stmt = sqlmodel.delete(sql.VoteCounter).where(
                via(sql.VoteCounter.release_key) == release_key
            )
            await self.__data.execute(vote_counter_delete_stmt)
            log.info(f"Deleted revision and vote counters for test release: {release_key}")

        # Filesystem deletions are more likely to have permission errors than database deletions
        # Therefore we do filesystem deletions first
        error = await self.__delete_release_data_filesystem(release_dirs, project_key, version)

        await self.__data.commit()

        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version=str(version),
            error=error,
        )
        return error

    async def __delete_release_data_filesystem(
        self, release_dirs: Sequence[safe.StatePath], project_key: safe.ProjectKey, version: safe.VersionKey
    ) -> str | None:
        delete_errors: list[str] = []
        for release_dir in release_dirs:
            if await aiofiles.os.path.isdir(release_dir):
                try:
                    log.info(f"Deleting filesystem directory: {release_dir}")
                    await util.delete_immutable_directory(
                        release_dir, reason=f"user {self.__asf_uid} is deleting release {project_key!s} {version!s}"
                    )
                    log.info(f"Successfully deleted directory: {release_dir}")
                except Exception as e:
                    log.exception(f"Error deleting filesystem directory {release_dir}:")
                    delete_errors.append(f"{release_dir}: {e!s}")
            else:
                log.warning(f"Filesystem directory not found, skipping deletion: {release_dir}")
        if delete_errors:
            return (
                f"Database records for '{project_key!s} {version!s}' deleted,"
                f" but failed to delete filesystem directories: {', '.join(delete_errors)}"
            )
        return None

    async def __check_eligibility(
        self,
        project_key: safe.ProjectKey,
        version: safe.VersionKey,
    ) -> str | None:
        release = await self.__data.release(project_key=str(project_key), version=str(version), _committee=True).get()
        if release is None:
            return "release no longer exists"
        if release.project.status != sql.ProjectStatus.ACTIVE:
            return f"release project '{release.project_key}' is not active"
        if release.phase not in FoundationAdmin.ELIGIBLE_PHASES:
            return f"release phase {release.phase.value} is not eligible for system deletion"
        now = datetime.datetime.now(datetime.UTC)
        age_days = (now - release.activity_at).days
        if age_days < constants.INACTIVITY_DELETE_DAYS:
            return f"release activity is only {age_days} days old; threshold is {constants.INACTIVITY_DELETE_DAYS}"
        if await self.__has_blocking_tasks(release):
            return "release has queued or active tasks"
        if await self.__has_blocking_quarantine(release):
            return "release has staging or pending quarantine rows"
        return None

    async def __has_blocking_quarantine(self, release: sql.Release) -> bool:
        via = sql.validate_instrumented_attribute
        stmt = (
            sqlmodel.select(sqlalchemy.func.count())
            .select_from(sql.Quarantined)
            .where(
                via(sql.Quarantined.release_key) == release.key,
                via(sql.Quarantined.status).in_(list(FoundationAdmin.BLOCKING_QUARANTINE_STATUSES)),
            )
        )
        result = await self.__data.execute(stmt)
        return int(result.scalar_one()) > 0

    async def __has_blocking_tasks(self, release: sql.Release) -> bool:
        via = sql.validate_instrumented_attribute
        stmt = (
            sqlmodel.select(sqlalchemy.func.count())
            .select_from(sql.Task)
            .where(
                via(sql.Task.project_key) == release.project_key,
                via(sql.Task.version_key) == release.version,
                via(sql.Task.status).in_(list(FoundationAdmin.BLOCKING_TASK_STATUSES)),
            )
        )
        result = await self.__data.execute(stmt)
        return int(result.scalar_one()) > 0

    async def __directory_state(self, path: safe.StatePath) -> bool | None:
        try:
            mode = (await asyncio.to_thread(path.path.lstat)).st_mode
        except FileNotFoundError:
            return None
        return stat.S_ISDIR(mode)

    async def __release_audit_log(self, task_args: args.ReleaseFinalise) -> int:
        marker = {
            "datetime": task_args.audit_until,
            "action": auditlog.RELEASE_ANNOUNCE_ACTION,
            "asf_uid": task_args.asf_uid,
            "project_key": str(task_args.project_key),
            "version_key": str(task_args.version_key),
            "revision_number": str(task_args.revision_number),
            "email_to": task_args.email_to,
            "email_cc": task_args.email_cc,
            "email_bcc": task_args.email_bcc,
        }
        return await auditlog.write_release_log(
            task_args.project_key,
            task_args.version_key,
            until=task_args.audit_until,
            marker=marker,
        )

    async def __remove_derived_directories(self, task_args: args.ReleaseFinalise) -> None:
        reason = f"release {task_args.project_key} {task_args.version_key} is announced and verified in SVN"
        archives_dir = paths.get_archives_dir() / task_args.project_key / task_args.version_key
        quarantined_dir = paths.get_quarantined_dir() / task_args.project_key / task_args.version_key
        archives_state = await self.__directory_state(archives_dir)
        quarantined_state = await self.__directory_state(quarantined_dir)
        if archives_state is False:
            raise datatypes.FailedError("The archives path is not a directory")
        if quarantined_state is False:
            raise datatypes.FailedError("The quarantined path is not a directory")
        if archives_state:
            await util.delete_immutable_directory(archives_dir, reason=reason)
        if not quarantined_state:
            return
        if await aiofiles.os.listdir(quarantined_dir):
            log.warning(f"Leaving the non-empty quarantine directory {quarantined_dir} in place")
            return
        await aiofiles.os.rmdir(quarantined_dir)

    async def __remove_release_directory(
        self,
        version_dir: safe.StatePath,
        tombstone_dir: safe.StatePath,
        version_dir_present: bool,
        task_args: args.ReleaseFinalise,
    ) -> None:
        reason = f"release {task_args.project_key} {task_args.version_key} is announced and verified in SVN"
        tombstone_state = await self.__directory_state(tombstone_dir)
        if tombstone_state is False:
            raise datatypes.FailedError("The tombstone path is not a directory")
        if tombstone_state:
            await util.delete_immutable_directory(tombstone_dir, reason=reason)
        if not version_dir_present:
            return
        await asyncio.to_thread(version_dir.path.chmod, 0o755)
        await aiofiles.os.rename(version_dir, tombstone_dir)
        await util.delete_immutable_directory(tombstone_dir, reason=reason)

    async def __verify_publication_export(
        self,
        committee: sql.Committee,
        task_args: args.ReleaseFinalise,
        revision_dir: safe.StatePath,
    ) -> None:
        try:
            internal_url = util.svn_publish_internal_url(committee, task_args.download_path_suffix)
        except ValueError as exc:
            raise datatypes.FailedError(f"SVN publish URL is not acceptable: {exc}") from exc
        temp_dir = await asyncio.to_thread(tempfile.mkdtemp, dir=paths.get_tmp_dir())
        try:
            export_path = pathlib.Path(temp_dir) / "export"
            try:
                await svn.export(internal_url, task_args.svn_revision, export_path, timeout_seconds=480.0)
            except svn.CommandExecutionError as exc:
                log.error(f"SVN publication export failed: {exc.output}")
                raise datatypes.FailedError(
                    f"The SVN publication could not be exported: {svn.error_message(exc)}"
                ) from None
            differences = await util.tree_differences(revision_dir.path, export_path)
            if unexpected := differences.only_in_other:
                log.warning(
                    f"The SVN publication contains {len(unexpected)} unexpected files; the first is {unexpected[0]}"
                )
            if missing := differences.only_in_base:
                raise datatypes.FailedError(
                    f"{len(missing)} files are missing from the SVN publication; the first is {missing[0]}"
                )
            if differing := differences.differing:
                raise datatypes.FailedError(
                    f"{len(differing)} files in the SVN publication differ from the local release files;"
                    f" the first is {differing[0]}"
                )
        finally:
            try:
                await aioshutil.rmtree(temp_dir)
            except OSError as exc:
                log.warning(f"Could not remove the publication check directory {temp_dir}: {exc}")
