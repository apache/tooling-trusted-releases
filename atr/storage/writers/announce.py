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
import datetime
import pathlib
import tempfile
from typing import TYPE_CHECKING, Final

import aioshutil
import sqlmodel

import atr.analysis as analysis
import atr.auditlog as auditlog
import atr.catalog_site as catalog_site
import atr.config as config
import atr.construct as construct
import atr.db as db
import atr.db.interaction as interaction
import atr.log as log
import atr.mail as mail
import atr.models.args as args
import atr.models.basic as basic
import atr.models.results as results
import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths
import atr.shared.distribution as distribution
import atr.storage as storage
import atr.storage.writers.release as release
import atr.svn as svn
import atr.util as util

if TYPE_CHECKING:
    from collections.abc import Sequence

_ALREADY_QUEUED: Final = "An announcement is already queued for this release"


class GeneralPublic:
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsGeneralPublic,
        data: db.Session,
    ):
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        self.__asf_uid = write.authorisation.asf_uid


class FoundationCommitter(GeneralPublic):
    def __init__(self, write: storage.Write, write_as: storage.WriteAsFoundationCommitter, data: db.Session):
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
    ):
        super().__init__(write, write_as, data)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key


class ReleaseManager(CommitteeParticipant):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsReleaseManager,
        data: db.Session,
        committee_key: str,
    ):
        super().__init__(write, write_as, data, committee_key)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key

    async def release(  # noqa: C901
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        preview_revision_number: safe.RevisionNumber | None,
        email_to: str,
        body: str,
        fullname: str,
        subject_template_hash: str | None = None,
        email_cc: list[str] | None = None,
        email_bcc: list[str] | None = None,
        *,
        acknowledge_unreachable: bool = False,
        auto_archive_prior: bool = False,
    ) -> None:
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            phase=sql.ReleasePhase.RELEASE_PREVIEW,
            _project_release_policy=True,
            _committee=True,
            _revisions=True,
            _distributions=True,
            _release_policy=True,
        ).demand(
            storage.AccessError(
                f"Release {project_key!s} {version_key!s} does not exist",
                status=404,
            )
        )
        if release.project.committee_key != self.__committee_key:
            raise storage.AccessError(f"Project {project_key} is not in committee {self.__committee_key}", status=403)
        storage.ensure_project_active(release.project)
        self.__write.ensure_release_writable(release)
        latest_revision_number = release.safe_latest_revision_number
        if (preview_revision_number is not None) and (preview_revision_number != latest_revision_number):
            raise storage.AccessError(
                f"Revision {preview_revision_number!s} is not the latest revision, {latest_revision_number!s}",
                status=409,
            )
        preview_revision_number = latest_revision_number

        # Loaded the release first so a project's stored announce recipients can
        # be folded into the permitted set before we validate the addresses.
        if (committee := release.project.committee) is None:
            raise storage.AccessError("Release has no committee - Invalid state", status=500)
        if outstanding := distribution.outstanding_message(release.distributions):
            raise storage.AccessError(outstanding, status=409)
        subject_template = await self.__ensure_message_permitted(
            release, project_key, committee, email_to, email_cc, email_bcc, subject_template_hash
        )

        # Substitute the subject template
        options = construct.AnnounceReleaseOptions(
            asfuid=self.__asf_uid,
            fullname=fullname,
            project_key=project_key,
            version_key=version_key,
            revision_number=preview_revision_number,
        )
        subject, _ = await construct.announce_release_subject_and_body(subject_template, "", options)

        # Prepare paths for file operations
        unfinished_revisions_path = paths.release_directory_base(release)
        unfinished_path = unfinished_revisions_path / release.unwrap_revision_number
        # TODO: This is not reliable because of race conditions
        # But it adds a layer of protection in most cases
        completed_publish = await interaction.release_completed_svn_publish_task_for_revision(
            project_key,
            release.safe_version_key,
            preview_revision_number,
            caller_data=self.__data,
        )
        if completed_publish is None:
            raise storage.AccessError(
                "This release cannot be announced until it has been published to SVN",
                status=409,
            )
        effective_download_path_suffix = self.__download_path_suffix_from_task(completed_publish)
        published_revision = self.__publish_revision_from_task(completed_publish)
        if published_revision is None:
            raise storage.AccessError("The completed SVN publish has no recorded revision - Invalid state", status=500)
        # A release is dated from its SVN commit, as that's when its files could first be downloaded.
        # The publish task completes as soon as the commit returns, so its completion time is the commit's
        release_date = completed_publish.completed or datetime.datetime.now(datetime.UTC)
        # The rows written at publish say where the files are now, which is where the publish put
        # them unless they were moved by hand since and the rows relocated to match. The publish
        # itself is still checked at its own revision and path, as that's what ATR committed
        published_rows = await self.__data.artifact(release_key=release.key, managed=True, _unannounced=True).all()
        current_download_path_suffix = self.__current_download_path_suffix(
            committee, published_rows, effective_download_path_suffix
        )
        try:
            kind = config.svn_publish_kind()
            public_url = util.publication_check_url(committee, current_download_path_suffix, util.DownloadFile.METADATA)
            current_url = util.svn_publish_internal_url(committee, current_download_path_suffix)
            published_url = util.svn_publish_internal_url(committee, effective_download_path_suffix)
        except ValueError as exc:
            log.warning(f"SVN publication target is not configured for {project_key!s} {version_key!s}: {exc}")
        else:
            if kind is config.SvnPublishKind.ASF_DISTRIBUTION:
                await self.__check_publication_artifacts(
                    unfinished_path, util.svn_publish_target(), public_url, current_url, acknowledge_unreachable
                )
            else:
                await self.__check_local_publication_artifacts(unfinished_path, published_url, published_revision)

        if (not config.is_dev_environment()) and (not await mail.relay_reachable()):
            raise storage.AccessError(
                "The mail relay appears to be unavailable, so the announcement cannot be sent."
                " Please check https://status.apache.org/ and try again later.",
                status=503,
            )

        audit_stamp = log.audit_datetime()
        finalise_args = args.ReleaseFinalise(
            asf_uid=self.__asf_uid,
            project_key=project_key,
            version_key=version_key,
            revision_number=preview_revision_number,
            svn_revision=published_revision,
            download_path_suffix=effective_download_path_suffix,
            email_to=email_to,
            email_cc=email_cc or [],
            email_bcc=email_bcc or [],
            audit_until=audit_stamp,
        )
        self.__write_as.append_to_audit_log(
            action=auditlog.RELEASE_ANNOUNCE_ACTION,
            datetime=audit_stamp,
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version_key=str(version_key),
            revision_number=str(preview_revision_number),
            email_to=email_to,
            email_cc=basic.as_json(email_cc or []),
            email_bcc=basic.as_json(email_bcc or []),
        )
        await asyncio.to_thread(log.audit_flush)

        try:
            self.__data.add(
                sql.Task(
                    status=sql.TaskStatus.QUEUED,
                    task_type=sql.TaskType.RELEASE_FINALISE,
                    task_args=finalise_args.model_dump(),
                    asf_uid=self.__asf_uid,
                    project_key=str(project_key),
                    version_key=str(version_key),
                    revision_number=str(preview_revision_number),
                )
            )
            task = sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.MESSAGE_SEND,
                task_args=args.Send(
                    email_sender=f"{self.__asf_uid}@apache.org",
                    email_to=email_to,
                    subject=subject,
                    body=body,
                    in_reply_to=None,
                    email_cc=email_cc or [],
                    email_bcc=email_bcc or [],
                    footer_category=mail.MailFooterCategory.NONE,
                ).as_task_args(),
                asf_uid=self.__asf_uid,
                project_key=str(project_key),
                version_key=str(version_key),
            )
            self.__data.add(task)

            # A release has been made, so tell the releases list. This is separate from the
            # announcement above, and goes out from noreply rather than the release manager
            notification = construct.release_notification(committee, release.project, str(version_key), release_date)
            self.__data.add(
                sql.Task(
                    status=sql.TaskStatus.QUEUED,
                    task_type=sql.TaskType.MESSAGE_SEND,
                    task_args=notification.as_task_args(),
                    asf_uid=self.__asf_uid,
                    project_key=str(project_key),
                    version_key=str(version_key),
                )
            )

            # A released version is a new page on the static site.
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, str(project_key))

            # The publish recorded the artifacts, and announcing is what puts them in the catalogue,
            # dated from the commit. A release published before the rows were written at publish has none,
            # so they're written here, before promotion deletes the revisions and cascade-deletes
            # the file state the classifications are read from
            await self.__ensure_uncatalogued(release)
            if published_rows:
                for row in published_rows:
                    row.dated = release_date
            else:
                await self.__write_artifact_rows(
                    release,
                    committee,
                    unfinished_path,
                    preview_revision_number,
                    published_revision,
                    effective_download_path_suffix,
                    release_date,
                )
            await self.__promote_in_database(release, preview_revision_number, release_date)
            self.__data.add(
                sql.LifecycleEvent(
                    project_key=release.project_key,
                    cycle_key=release.cycle_key,
                    version_key=release.key,
                    event=sql.LifecycleEventType.RELEASE,
                    effective=release_date,
                    reference_urls=[f"https://lists.apache.org/list.html?{email_to}"],
                )
            )
            await self.__data.commit()
        except storage.AccessError:
            raise
        except Exception as e:
            raise storage.AccessError("Error queuing announcement", status=500) from e
        await self.__archive_prior_release(release, auto_archive_prior)

    async def queue(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        revision_number: safe.RevisionNumber,
        email_to: str,
        body: str,
        fullname: str,
        subject_template_hash: str,
        email_cc: list[str] | None = None,
        email_bcc: list[str] | None = None,
        *,
        auto_archive_prior: bool = False,
    ) -> None:
        """Queue an announcement to be sent once the release can be announced."""
        release = await self.__release_preview(project_key, version_key)
        if release.expedited:
            raise storage.AccessError("The announcement of an expedited release cannot be queued", status=403)
        if revision_number != release.safe_latest_revision_number:
            raise storage.AccessError(
                f"Revision {revision_number!s} is not the latest revision, {release.safe_latest_revision_number!s}",
                status=409,
            )
        if (committee := release.project.committee) is None:
            raise storage.AccessError("Release has no committee - Invalid state", status=500)
        await self.__ensure_message_permitted(
            release, project_key, committee, email_to, email_cc, email_bcc, subject_template_hash
        )
        if await interaction.release_queued_announcement(project_key, version_key, self.__data) is not None:
            raise storage.AccessError(_ALREADY_QUEUED, status=409)
        queued = sql.Task(
            task_type=sql.TaskType.ANNOUNCE_WHEN_READY,
            task_args=args.AnnounceWhenReady(
                asf_uid=self.__asf_uid,
                fullname=fullname,
                project_key=project_key,
                version_key=version_key,
                revision_number=revision_number,
                email_to=email_to,
                email_cc=email_cc or [],
                email_bcc=email_bcc or [],
                body=body,
                subject_template_hash=subject_template_hash,
                auto_archive_prior=auto_archive_prior,
            ).model_dump(),
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version_key=str(version_key),
            revision_number=str(revision_number),
        )
        self.__data.add(queued)
        # Writing takes the database lock, so of two requests at once only the first sees itself alone
        await self.__data.flush()
        waiting = await self.__data.task(
            task_type=sql.TaskType.ANNOUNCE_WHEN_READY,
            status_in=[sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE],
            project_key=str(project_key),
            version_key=str(version_key),
        ).all()
        if len(waiting) > 1:
            await self.__data.rollback()
            raise storage.AccessError(_ALREADY_QUEUED, status=409)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            operation="announce_queue",
            project_key=str(project_key),
            version_key=str(version_key),
            revision_number=str(revision_number),
        )

    async def queue_cancel(self, project_key: safe.ProjectKey, version_key: safe.VersionKey) -> None:
        """Cancel the announcement queued for the release."""
        via = sql.validate_instrumented_attribute
        await self.__release_preview(project_key, version_key)
        # Only one that hasn't been picked up, as a worker may be sending it
        cancelled = await self.__data.execute_query(
            sqlmodel.delete(sql.Task).where(
                via(sql.Task.task_type) == sql.TaskType.ANNOUNCE_WHEN_READY,
                via(sql.Task.status) == sql.TaskStatus.QUEUED,
                via(sql.Task.project_key) == str(project_key),
                via(sql.Task.version_key) == str(version_key),
            )
        )
        await self.__data.commit()
        rowcount: int = getattr(cancelled, "rowcount", 0)
        if rowcount == 0:
            raise storage.AccessError("No queued announcement could be cancelled for this release", status=409)
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            operation="announce_queue_cancel",
            project_key=str(project_key),
            version_key=str(version_key),
        )

    async def __archive_prior_release(self, release_row: sql.Release, auto_archive_prior: bool) -> None:
        if not auto_archive_prior:
            return
        if not release_row.archive_prior_release:
            return
        if not (await interaction.release_settings(release_row, self.__data)).policy_auto_archive_prior_release:
            return
        archive_prior = await interaction.prior_release_for_archive(
            release_row.project,
            release_row.version,
            caller_data=self.__data,
        )
        if archive_prior is None:
            return
        if archive_prior.project_key != release_row.project_key:
            raise storage.AccessError("Release announced, but resolved prior release belongs to another project")
        try:
            archive_error = await self.__archive_release(
                release_row.safe_project_key,
                archive_prior.safe_version_key,
                archive_prior,
            )
        except Exception as e:
            raise storage.AccessError(
                f"Release announced, but archiving prior release '{archive_prior.version}' failed: {e!s}",
                status=500,
            ) from e
        if archive_error is not None:
            raise storage.AccessError(
                f"Release announced, but archiving prior release '{archive_prior.version}' failed: {archive_error}",
                status=500,
            )

    async def __archive_release(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        release_row: sql.Release,
    ) -> str | None:
        return await release.archive_release_core(
            self.__data,
            self.__write_as,
            self.__asf_uid,
            project_key,
            version_key,
            release_row,
            sql.ArchiveSource.AUTO_PRIOR,
        )

    async def __check_local_publication_artifacts(
        self,
        unfinished_path: safe.StatePath,
        internal_url: str,
        svn_revision: int,
    ) -> None:
        temp_dir = await asyncio.to_thread(tempfile.mkdtemp, dir=paths.get_tmp_dir())
        try:
            export_path = pathlib.Path(temp_dir) / "export"
            try:
                await svn.export(internal_url, svn_revision, export_path)
            except svn.CommandExecutionError as exc:
                log.warning(f"SVN export failed for revision {svn_revision}: {exc}")
                raise storage.AccessError(
                    "The local SVN publish repository could not be checked.",
                    status=409,
                ) from None
            differences = await util.tree_differences(unfinished_path.path, export_path)
            if unexpected := differences.only_in_other:
                log.warning(
                    f"The SVN publication contains {len(unexpected)} unexpected files; the first is {unexpected[0]}"
                )
            if missing := differences.only_in_base:
                raise storage.AccessError(
                    f"This release cannot be announced, because {len(missing)} files are missing from the"
                    f" SVN publication; the first missing file is {missing[0]}.",
                    status=409,
                )
            if differing := differences.differing:
                raise storage.AccessError(
                    f"This release cannot be announced, because {len(differing)} files in the SVN publication"
                    f" differ from the release files; the first differing file is {differing[0]}.",
                    status=409,
                )
        finally:
            try:
                await aioshutil.rmtree(temp_dir)
            except OSError as exc:
                log.warning(f"Could not remove the publication check directory {temp_dir}: {exc}")

    async def __check_publication_artifacts(
        self,
        unfinished_path: safe.StatePath,
        target: util.SvnPublishTarget,
        public_url: str,
        internal_url: str,
        acknowledge_unreachable: bool,
    ) -> None:
        rel_paths = await self.__artifact_rel_paths(unfinished_path)
        if not rel_paths:
            return
        summary = await util.check_propagation(target, public_url, rel_paths)
        if summary.unprobed:
            log.warning(
                f"Propagation check for {public_url} probed {summary.total} of {len(rel_paths)} artifacts;"
                f" {summary.unprobed} were not checked"
            )
        if missing := summary.missing:
            gone = await self.__missing_from_svn(internal_url, [outcome.rel_path for outcome in missing])
            if gone:
                raise storage.PublicationMissingError(
                    f"This release cannot be announced, because {len(gone)} of the files ATR published are no"
                    f" longer in SVN where it put them; the first is {gone[0]}. They may have been moved or"
                    " removed after publishing. Please don't copy them back only to announce, as removing"
                    " the copies afterwards archives the release.",
                    status=409,
                )
            raise storage.PublicationMissingError(
                f"This release cannot be announced yet, because only {summary.reachable} of {summary.total}"
                f" checked artifacts are available on every download server; the first missing artifact is"
                f" {missing[0].public_url} ({missing[0].error}). Publication may still be propagating, so please"
                " try again later.",
                status=409,
            )
        if blocked := summary.blocked:
            raise storage.AccessError(
                f"This release cannot be announced, because {len(blocked)} of {summary.total} checked artifacts"
                f" are not publicly accessible; the first is {blocked[0].public_url} ({blocked[0].error}).",
                status=409,
            )
        unreachable = summary.unreachable
        if not unreachable:
            return
        first = unreachable[0]
        if acknowledge_unreachable:
            log.warning(
                f"Announcing despite an unreachable download server; first failure: {first.public_url} ({first.error})"
            )
            return
        raise storage.PropagationUnreachableError(
            f"The download server could not be checked ({first.error}). It may be experiencing an outage;"
            " see https://status.apache.org/ for its status.",
            status=503,
        )

    async def __artifact_rel_paths(self, preview_path: safe.StatePath) -> list[str]:
        rel_paths: list[str] = []
        async for rel in util.paths_recursive(preview_path):
            rel_str = str(rel)
            if analysis.is_artifact(rel_str):
                rel_paths.append(rel_str)
        rel_paths.sort()
        return rel_paths

    async def __missing_from_svn(self, internal_url: str, rel_paths: list[str]) -> list[str]:
        # The download server trails SVN, so a file missing there might still be on its way. One
        # that's gone from SVN too was moved or removed by hand. If SVN can't be read we can't tell
        # the two apart, so we treat it as still propagating
        try:
            present = set(await svn.list_files(internal_url))
        except (svn.CommandExecutionError, ValueError) as exc:
            log.warning(f"Could not list {internal_url} to check for moved files: {exc}")
            return []
        return [rel_path for rel_path in rel_paths if rel_path not in present]

    def __current_download_path_suffix(
        self, committee: sql.Committee, rows: Sequence[sql.Artifact], published: safe.RelPath | None
    ) -> safe.RelPath | None:
        if not rows:
            return published
        try:
            return release.recorded_download_path_suffix(committee, rows)
        except ValueError as exc:
            raise storage.AccessError(
                f"This release cannot be announced, because {exc}. Relocate them to the one directory they are in.",
                status=409,
            ) from None

    def __download_path_suffix_from_task(self, task: sql.Task) -> safe.RelPath | None:
        candidate = task.task_args.get("download_path_suffix")
        if isinstance(candidate, str) and candidate:
            return safe.RelPath(candidate)
        return None

    def __publish_revision_from_task(self, task: sql.Task) -> int | None:
        result = task.result
        if isinstance(result, results.SvnPublish):
            return result.svn_revision
        if isinstance(result, dict):
            candidate = result.get("svn_revision")
            if isinstance(candidate, int):
                return candidate
        return None

    async def __ensure_message_permitted(
        self,
        release: sql.Release,
        project_key: safe.ProjectKey,
        committee: sql.Committee,
        email_to: str,
        email_cc: list[str] | None,
        email_bcc: list[str] | None,
        subject_template_hash: str | None,
    ) -> str:
        """Check the recipients and the subject template hash, and return the subject template."""
        permitted = util.permitted_announce_recipients(
            self.__asf_uid, committee=committee, settings=await interaction.release_settings(release, self.__data)
        )
        all_addrs = [email_to] + (email_cc or []) + (email_bcc or [])
        for addr in all_addrs:
            if addr not in permitted:
                raise storage.AccessError(f"You are not permitted to send announcements to {addr}", status=403)
        try:
            util.validate_no_duplicate_recipients(all_addrs)
        except ValueError as e:
            raise storage.AccessError(str(e), status=400) from e
        subject_template = await construct.announce_release_subject_default(project_key, release.safe_version_key)
        if subject_template_hash is not None:
            current_hash = construct.template_hash(subject_template)
            if current_hash != subject_template_hash:
                raise storage.AccessError("Subject template has been modified since the form was loaded", status=409)
        return subject_template

    async def __promote_in_database(
        self,
        release: sql.Release,
        preview_revision_number: safe.RevisionNumber,
        release_date: datetime.datetime,
    ) -> None:
        """Promote a release preview to a release and delete its old revisions."""
        via = sql.validate_instrumented_attribute

        # One could have been unignored since the announcement started, so the update only applies
        # if none are still being looked for
        outstanding = sqlmodel.select(sql.Distribution.release_key).where(
            via(sql.Distribution.release_key) == release.key,
            via(sql.Distribution.status) == sql.DistributionStatus.CHECKING,
        )
        update_stmt = (
            sqlmodel.update(sql.Release)
            .where(
                via(sql.Release.key) == release.key,
                via(sql.Release.phase) == sql.ReleasePhase.RELEASE_PREVIEW,
                sql.latest_revision_number_query() == str(preview_revision_number),
                ~outstanding.exists(),
            )
            .values(
                phase=sql.ReleasePhase.RELEASE,
                released=release_date,
            )
        )
        update_result = await self.__data.execute_query(update_stmt)
        # Avoid a type error with update_result.rowcount
        # Could not find another way to do it, other than using a Protocol
        rowcount: int = getattr(update_result, "rowcount", 0)
        if rowcount != 1:
            current = await self.__data.execute_query(
                sqlmodel.select(sql.Distribution)
                .where(via(sql.Distribution.release_key) == release.key)
                .execution_options(populate_existing=True)
            )
            if message := distribution.outstanding_message(current.scalars().all()):
                raise storage.AccessError(message, status=409)
            raise storage.AccessError("A newer revision appeared, please refresh and try again.", status=409)

        delete_revisions_stmt = sqlmodel.delete(sql.Revision).where(
            via(sql.Revision.release_key) == release.key,
        )
        await self.__data.execute_query(delete_revisions_stmt)

    async def __ensure_uncatalogued(self, release: sql.Release) -> None:
        # The rows ATR wrote at publish are not in the catalogue yet, so anything found here was
        # catalogued from outside ATR
        catalogued = self.__data.artifact(project_key=release.project_key, version=release.version)
        if await catalogued.limit(1).get() is not None:
            raise storage.AccessError("This version is already in the release catalog", status=409)

    async def __release_preview(self, project_key: safe.ProjectKey, version_key: safe.VersionKey) -> sql.Release:
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            phase=sql.ReleasePhase.RELEASE_PREVIEW,
            _committee=True,
            _project_release_policy=True,
        ).demand(storage.AccessError(f"Release {project_key!s} {version_key!s} does not exist", status=404))
        if release.project.committee_key != self.__committee_key:
            raise storage.AccessError(f"Project {project_key} is not in committee {self.__committee_key}", status=403)
        storage.ensure_project_active(release.project)
        self.__write.ensure_release_writable(release)
        return release

    async def __write_artifact_rows(
        self,
        release_row: sql.Release,
        committee: sql.Committee,
        files_path: safe.StatePath,
        revision_number: safe.RevisionNumber,
        svn_revision: int,
        download_path_suffix: safe.RelPath | None,
        dated: datetime.datetime,
    ) -> None:
        await release.record_published_artifacts(
            self.__data,
            release_row,
            committee,
            files_path,
            revision_number,
            svn_revision,
            download_path_suffix,
            dated,
        )


class CommitteeMember(ReleaseManager):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsCommitteeMember,
        data: db.Session,
        committee_key: str,
    ):
        super().__init__(write, write_as, data, committee_key)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key
