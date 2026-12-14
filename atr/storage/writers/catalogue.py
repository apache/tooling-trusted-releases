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

import datetime
from typing import Final, NamedTuple

import sqlalchemy
import sqlmodel

import atr.catalog_site as catalog_site
import atr.config as config
import atr.cycles as cycles
import atr.db as db
import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths
import atr.shared.catalogue_diff as catalogue_diff
import atr.shared.catalogue_import as catalogue_import
import atr.shared.catalogue_rows as catalogue_rows
import atr.shared.repoint as repoint
import atr.storage as storage
import atr.storage.writers.release as release_writer
import atr.svn as svn

# SQLite allows 999 bound variables by default, and an artifact key is three of them
_DELETE_CHUNK: Final[int] = 300

type ArtifactFacts = tuple[str | None, int | None, str | None, str | None, str | None]


class ArtifactMove(NamedTuple):
    # What a move did beyond the row itself
    created_release: bool
    dropped_source: bool


class DistMove(NamedTuple):
    svn_revision: int | None
    files: int


class _DistMovePlan(NamedTuple):
    # One svnmucc commit's worth of work, all relative to the publish root
    make_dirs: list[str]
    moves: list[tuple[str, str]]
    remove: list[str]
    files: int


class _DistMoveSubject(NamedTuple):
    committee_key: str
    committee_dir: str
    source: str
    # Every file the rows record, relative to the source directory
    recorded: list[str]


class FoundationAdmin:
    def __init__(self, write: storage.Write, write_as: storage.WriteAsFoundationAdmin, data: db.Session):
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid

    async def move_project(self, project_key: safe.ProjectKey, dest_committee_key: safe.CommitteeKey) -> None:
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            project = await self.__data.project(key=str(project_key)).get()
            if project is None:
                raise storage.AccessError(f"Project '{project_key}' not found.", status=404)
            await self._ensure_catalog_only(str(project_key))
            dest = await self.__data.committee(key=str(dest_committee_key)).get()
            if dest is None:
                raise storage.AccessError(f"No destination committee '{dest_committee_key}'.", status=404)
            project.committee_key = str(dest_committee_key)
            project.mark_updated(by=self.__asf_uid, update_type=sql.UpdateType.MANUAL)
            # The project changes committee, so both the old and new indexes go stale
            await catalog_site.queue_full_regeneration(self.__data, self.__asf_uid)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            moved_to=str(dest_committee_key),
        )

    async def move_release(self, release_key: safe.ReleaseKey, target_project_key: safe.ProjectKey) -> None:
        old_key = str(release_key)
        to_project = str(target_project_key)
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release = await self.__data.get(sql.Release, old_key)
            if release is None:
                raise storage.AccessError(f"Release '{old_key}' not found.", status=404)
            # Capture the source project and version before the re-point expires the row
            from_project = release.project_key
            version = release.version
            await self._ensure_release_catalog_only(old_key)
            if await self.__data.project(key=to_project).get() is None:
                raise storage.AccessError(f"Target project '{to_project}' not found.", status=404)
            if from_project == to_project:
                raise storage.AccessError("The release is already in that project.", status=400)
            new_key = f"{to_project}-{version}"
            if await self.__data.get(sql.Release, new_key) is not None:
                raise storage.AccessError(f"Target already has release {new_key}.", status=409)
            await self.__data.execute(sqlalchemy.text("PRAGMA defer_foreign_keys=ON"))
            await self._repoint_release_rows(old_key, from_project, version, to_project)
            # The release leaves one project's subtree and joins another, so both regenerate
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, from_project)
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, to_project)
            await self._assert_fk_integrity()
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            moved_release=old_key,
            moved_to_project=to_project,
        )

    async def relocate_artifact(
        self, release_key: safe.ReleaseKey, artifact_path: str, directory: safe.RelPath | None
    ) -> None:
        # Only the row's idea of where its files live changes, so a managed release is fine
        # here: its revision files are untouched, and this is how a hand move in dist after an
        # ATR publish gets reflected.
        key = str(release_key)
        path = artifact_path
        new_directory = str(directory) if (directory is not None) else None
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release, row = await self._artifact_row(key, path)
            if row.download_path_suffix == new_directory:
                raise storage.AccessError("The artifact is already in that directory.", status=400)
            row.download_path_suffix = new_directory
            await self.__data.flush()
            await self._follow_relocated_publication(release)
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, release.project_key)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            relocated_artifact=path,
            release_key=key,
            directory=new_directory,
        )

    async def move_release_on_dist(
        self, release_key: safe.ReleaseKey, directory: safe.RelPath, whole_directory: bool
    ) -> DistMove:
        # Moves the files of a release that's published but not yet announced, then points its
        # rows at the new directory. The dist watcher ignores ATR's own commits, so the rows
        # can't wait for it to notice. The move commits first, as a row pointing at files that
        # didn't move is worse than files Relocate can catch the rows up to
        key = str(release_key)
        target = str(directory)
        publish_url = config.get().SVN_PUBLISH_URL
        if not publish_url:
            raise storage.AccessError("No SVN publish area is configured.", status=503)
        root_url = publish_url.rstrip("/")
        subject = await self._dist_move_subject(key, target)
        source = subject.source
        # Let go of the read before going out to SVN, so the write later starts clean
        await self.__data.rollback()
        # A release published flat into the committee's own directory shares it with everything
        # else the committee has, so only its own files can go
        if whole_directory and (source == subject.committee_dir):
            raise storage.AccessError(
                f"The files are in {source}, the committee's own directory, so move the files instead.", status=409
            )
        base_revision = (await svn.SvnInfo.from_url(root_url)).revision_number
        if whole_directory:
            plan = await _directory_move_plan(root_url, source, target, base_revision)
        else:
            plan = await _file_move_plan(
                root_url, source, target, subject.committee_dir, subject.recorded, base_revision
            )
        message = (
            f"Move {key} from {source} to {target}\n\n"
            f"Committee: {subject.committee_key}\n"
            "Tool: ATR\n"
            f"Moved by {self.__asf_uid} via ATR"
        )
        output = await svn.move_paths(
            root_url, plan.moves, self.__asf_uid, message, base_revision, plan.make_dirs, plan.remove
        )
        revision = svn.parse_svnmucc_revision(output)
        await self._relocate_release_rows(key, source, target)
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            moved_on_dist=key,
            source=source,
            directory=target,
            whole_directory=whole_directory,
            svn_revision=revision,
        )
        return DistMove(svn_revision=revision, files=plan.files)

    async def remove_artifact(self, release_key: safe.ReleaseKey, artifact_path: str) -> None:
        # A managed row carries the signing provenance ATR vouched for, and losing it drops the
        # release's certified badge, so only an unmanaged row (a seed or watcher duplicate) goes
        key = str(release_key)
        path = artifact_path
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release, row = await self._artifact_row(key, path)
            if row.managed:
                raise storage.AccessError(
                    f"Artifact '{path}' is managed by ATR; relocate it rather than removing it.", status=409
                )
            await self.__data.delete(row)
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, release.project_key)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            removed_artifact=path,
            release_key=key,
        )

    async def move_artifact(
        self, release_key: safe.ReleaseKey, artifact_path: str, target_project_key: safe.ProjectKey
    ) -> ArtifactMove:
        # The row keeps its version and its dist directory - only the attribution changes. A
        # managed row stays put, as its release workflow lives under the source project. The
        # target release is created when the version isn't catalogued there yet, and a source
        # release left with no rows goes with its events
        key = str(release_key)
        path = artifact_path
        target_key = str(target_project_key)
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release, row = await self._artifact_row(key, path)
            source_project = release.project_key
            if row.managed:
                raise storage.AccessError(
                    f"Artifact '{path}' is managed by ATR, so it stays with its release.", status=409
                )
            if source_project == target_key:
                raise storage.AccessError("The artifact is already in that project.", status=400)
            target_project = await self.__data.get(sql.Project, target_key)
            if target_project is None:
                raise storage.AccessError(f"Target project '{target_key}' not found.", status=404)
            if await self.__data.get(sql.Artifact, (target_key, release.version, path)) is not None:
                raise storage.AccessError(f"{target_key} {release.version} already has {path}.", status=409)
            target_release = await self.__data.get(sql.Release, f"{target_key}-{release.version}")
            created_release = target_release is None
            if target_release is None:
                target_release = await self._catalogue_release_like(release, target_project)
            await self.__data.execute(sqlalchemy.text("PRAGMA defer_foreign_keys=ON"))
            row.project_key = target_key
            row.release_key = target_release.key
            await self.__data.flush()
            dropped_source = await self._drop_release_if_empty(key)
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, source_project)
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, target_key)
            await self._assert_fk_integrity()
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            moved_artifact=path,
            release_key=key,
            moved_to_project=target_key,
        )
        return ArtifactMove(created_release=created_release, dropped_source=dropped_source)

    async def archive_project(self, project_key: safe.ProjectKey) -> None:
        status = await self._set_project_status(project_key, archive=True)
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid, archived_project=str(project_key), status=status.value
        )

    async def restore_project(self, project_key: safe.ProjectKey) -> None:
        await self._set_project_status(project_key, archive=False)
        self.__write_as.append_to_audit_log(asf_uid=self.__asf_uid, restored_project=str(project_key))

    async def _set_project_status(self, project_key: safe.ProjectKey, *, archive: bool) -> sql.ProjectStatus:
        key = str(project_key)
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            project = await self.__data.project(key=key, _committee=True).get()
            if project is None:
                raise storage.AccessError(f"Project '{key}' not found.", status=404)
            # Archiving matches what the PMC's own archival does, unless the committee is gone,
            # in which case the project retires with it. A restore brings back either, so an
            # admin can undo a retirement that was a mistake
            if archive:
                if not project.is_active:
                    raise storage.AccessError(f"Project '{key}' is {project.status.value}, not active.", status=409)
                # A retired podling's projects are retired too, though they're not in the Attic
                committee = project.committee
                retired = (committee is not None) and (committee.is_archived or committee.in_attic)
                status = sql.ProjectStatus.RETIRED if retired else sql.ProjectStatus.DORMANT
            else:
                if not project.is_archived:
                    raise storage.AccessError(f"Project '{key}' is {project.status.value}, not archived.", status=409)
                status = sql.ProjectStatus.ACTIVE
            # the committee index sorts projects into current and archived by status, so the whole site goes stale
            project.status = status
            project.mark_updated(by=self.__asf_uid, update_type=sql.UpdateType.MANUAL)
            await catalog_site.queue_full_regeneration(self.__data, self.__asf_uid)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        return status

    async def archive_release(self, release_key: safe.ReleaseKey) -> None:
        key = str(release_key)
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release = await self.__data.get(sql.Release, key)
            if release is None:
                raise storage.AccessError(f"Release '{key}' not found.", status=404)
            if release.is_archived:
                raise storage.AccessError(f"Release '{key}' is already archived.", status=409)
            # A catalogue archive only ever acts on a current release
            release.is_archived = True
            release.archive_source = sql.ArchiveSource.CATALOG_ADMIN
            release_writer.queue_svn_unpublish(self.__data, self.__asf_uid, release)
            await catalog_site.queue_full_regeneration(self.__data, self.__asf_uid)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(asf_uid=self.__asf_uid, archived_release=str(release_key))

    async def restore_release(self, release_key: safe.ReleaseKey) -> None:
        key = str(release_key)
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release = await self.__data.get(sql.Release, key)
            if release is None:
                raise storage.AccessError(f"Release '{key}' not found.", status=404)
            if not release.is_archived:
                raise storage.AccessError(f"Release '{key}' is already active.", status=409)
            # Only an existing archival (no tracked source, from before removal existed) left the
            # files in place, so only they can be brought back.
            if release.archive_source is not None:
                raise storage.AccessError(
                    f"Release '{key}' was removed from the distribution area, so its files"
                    " are gone and it can't be restored to current; republish it to bring it back.",
                    status=409,
                )
            # Clear the source and date with the flag, so a later archival records its own
            # reason and time.
            release.is_archived = False
            release.archived = None
            release.archive_source = None
            await catalog_site.queue_full_regeneration(self.__data, self.__asf_uid)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(asf_uid=self.__asf_uid, restored_release=str(release_key))

    async def redate_release(self, release_key: safe.ReleaseKey, released: datetime.datetime) -> None:
        key = str(release_key)
        now = datetime.datetime.now(datetime.UTC)
        if released > now:
            raise storage.AccessError(f"Release date {released.date().isoformat()} is in the future.", status=400)
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release = await self.__data.get(sql.Release, key)
            if release is None:
                raise storage.AccessError(f"Release '{key}' not found.", status=404)
            if release.phase != sql.ReleasePhase.RELEASE:
                raise storage.AccessError(
                    f"Release '{key}' has not been released, so there is no date to correct.", status=409
                )
            if release.released == released:
                raise storage.AccessError(
                    f"Release '{key}' is already dated {released.date().isoformat()}.", status=409
                )
            previous = release.released
            release.released = released
            # The lifecycle trail is append-only, so a correction withdraws the release event
            # that carried the wrong date and records a fresh one. Readers take the most recent
            # event of a kind, so they see the new date; the withdraw row is the audit signal
            # that the old one no longer stands
            via = sql.validate_instrumented_attribute
            prior_event_id = (
                await self.__data.execute(
                    sqlmodel.select(via(sql.LifecycleEvent.id))
                    .where(
                        via(sql.LifecycleEvent.version_key) == key,
                        via(sql.LifecycleEvent.event) == sql.LifecycleEventType.RELEASE,
                    )
                    .order_by(via(sql.LifecycleEvent.published).desc(), via(sql.LifecycleEvent.id).desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if prior_event_id is not None:
                self.__data.add(
                    sql.LifecycleEvent.withdrawing(
                        prior_event_id,
                        project_key=release.project_key,
                        cycle_key=release.cycle_key,
                        version_key=key,
                        when=now,
                    )
                )
            self.__data.add(
                sql.LifecycleEvent(
                    project_key=release.project_key,
                    cycle_key=release.cycle_key,
                    version_key=key,
                    event=sql.LifecycleEventType.RELEASE,
                    effective=released,
                    published=now,
                )
            )
            # The date shows on the project's catalogue pages and orders its releases
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, release.project_key)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            redated_release=key,
            released=released.isoformat(),
            previously=previous.isoformat() if (previous is not None) else None,
        )

    async def rename_project(self, old_key: safe.ProjectKey, new_key: safe.ProjectKey, new_name: str | None) -> None:
        old = str(old_key)
        new = str(new_key)
        if old == new:
            raise storage.AccessError("The new key matches the current key.", status=400)
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            project = await self.__data.project(key=old).get()
            if project is None:
                raise storage.AccessError(f"Project '{old}' not found.", status=404)
            await self._ensure_catalog_only(old)
            if await self.__data.project(key=new).get() is not None:
                raise storage.AccessError(f"A project '{new}' already exists; use rehome to merge.", status=409)
            await self._repoint(old, new)
            if new_name is not None:
                renamed = await self.__data.project(key=new).get()
                if renamed is None:
                    raise storage.AccessError("The renamed project could not be reloaded.", status=500)
                renamed.name = new_name
            # Same committee and the project stays put, so its subtree regenerates in place
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, new)
            await self._assert_fk_integrity()
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            renamed_from=old,
            renamed_to=new,
        )

    async def rehome_project(self, source_key: safe.ProjectKey, target_key: safe.ProjectKey) -> None:
        source = str(source_key)
        target = str(target_key)
        if source == target:
            raise storage.AccessError("Source and target are the same project.", status=400)
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            if await self.__data.project(key=source).get() is None:
                raise storage.AccessError(f"Project '{source}' not found.", status=404)
            if await self.__data.project(key=target).get() is None:
                raise storage.AccessError(f"Target project '{target}' not found.", status=404)
            await self._ensure_catalog_only(source)
            await self._ensure_catalog_only(target)
            collisions = await self._collisions(source, target)
            if collisions:
                listed = ", ".join(f"{c.kind} {c.key}" for c in collisions)
                raise storage.AccessError(f"Rehome halted on collision: {listed}", status=409)

            await self.__data.execute(sqlalchemy.text("PRAGMA defer_foreign_keys=ON"))
            source_release_keys = await self._release_keys(source)
            source_cycle_keys = await self._cycle_keys(source)
            moved_keys = await self._rehome_rows(source, target, source_release_keys)
            await self._rehome_cycles(target, moved_keys, source_cycle_keys)
            await self._drop_project(source)
            # The source project is gone and its committee index with it, so rebuild the whole site
            await catalog_site.queue_full_regeneration(self.__data, self.__asf_uid)
            await self._assert_fk_integrity()
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(asf_uid=self.__asf_uid, rehomed_from=source, rehomed_to=target)

    async def _rehome_rows(self, source: str, target: str, source_release_keys: list[str]) -> list[str]:
        via = sql.validate_instrumented_attribute
        # Sub-projects of the source reparent onto the target
        await self.__data.execute(
            sqlmodel.update(sql.Project)
            .where(via(sql.Project.super_project_key) == source)
            .values(super_project_key=target)
        )
        # Each release moves under the target project; its cycle is resolved later
        releases = await self.__data.release(project_key=source).all()
        moved_keys = [f"{target}-{release.version}" for release in releases]
        for release in releases:
            await self.__data.execute(
                sqlmodel.update(sql.Release)
                .where(via(sql.Release.key) == release.key)
                .values(key=f"{target}-{release.version}", project_key=target)
            )
        # Release-key children rewrite their prefix; project-key children point at the target
        release_child_refs = [(model, attr) for model, attr in repoint.RELEASE_KEY_REFS if model is not sql.Release]
        await self._rewrite_prefix(release_child_refs, source_release_keys, source, target)
        # Expected distributions, security options and cycle overrides are the source's own
        # configuration, like its cycles, and could clash with the target's, so they go with the
        # source rather than moving
        stays = (
            sql.Project,
            sql.ProjectCycle,
            sql.Release,
            sql.ExpectedDistribution,
            sql.ProjectSecurityOptions,
            sql.CycleOverrides,
        )
        for model, attr in repoint.PROJECT_KEY_REFS:
            if model in stays:
                continue
            column = via(getattr(model, attr))
            await self.__data.execute(sqlmodel.update(model).where(column == source).values(**{attr: target}))
        return moved_keys

    async def _rehome_cycles(self, target: str, moved_keys: list[str], source_cycle_keys: list[str]) -> None:
        via = sql.validate_instrumented_attribute
        # Re-resolve cycle membership for the moved releases against the target's scheme
        self.__data.expire_all()
        target_project = await self.__data.project(key=target).get()
        if target_project is None:
            raise storage.AccessError("The rehome target could not be reloaded.", status=500)
        await cycles.reassign_release_cycles(self.__data, target_project)
        # Align each moved release's lifecycle events with its resolved cycle
        for moved_key in moved_keys:
            moved_release = await self.__data.get(sql.Release, moved_key)
            if moved_release is None:
                raise storage.AccessError("A moved release could not be reloaded.", status=500)
            await self.__data.execute(
                sqlmodel.update(sql.LifecycleEvent)
                .where(via(sql.LifecycleEvent.version_key) == moved_key)
                .values(cycle_key=moved_release.cycle_key)
            )
        # Release-less events left on a source cycle fall back to the target default
        await self.__data.execute(
            sqlmodel.update(sql.LifecycleEvent)
            .where(via(sql.LifecycleEvent.cycle_key).in_(source_cycle_keys))
            .values(cycle_key=f"{target}-default")
        )

    async def _drop_project(self, source: str) -> None:
        via = sql.validate_instrumented_attribute
        await self.__data.execute(sqlmodel.delete(sql.ProjectCycle).where(via(sql.ProjectCycle.project_key) == source))
        await self.__data.execute(sqlmodel.delete(sql.Project).where(via(sql.Project.key) == source))

    async def delete_project(self, project_key: safe.ProjectKey) -> None:
        key = str(project_key)
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            if await self.__data.project(key=key).get() is None:
                raise storage.AccessError(f"Project '{key}' not found.", status=404)
            await self._ensure_catalog_only(key)
            await self.__data.execute(sqlalchemy.text("PRAGMA defer_foreign_keys=ON"))
            await self._delete_project_rows(key)
            # The committee index can't regenerate through a project that no longer exists
            await catalog_site.queue_full_regeneration(self.__data, self.__asf_uid)
            await self._assert_fk_integrity()
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(asf_uid=self.__asf_uid, deleted_project=key)

    async def _delete_project_rows(self, key: str) -> None:
        via = sql.validate_instrumented_attribute
        release_keys = await self._release_keys(key)
        cycle_keys = await self._cycle_keys(key)

        # Sub-projects survive with their super pointer cleared
        await self.__data.execute(
            sqlmodel.update(sql.Project).where(via(sql.Project.super_project_key) == key).values(super_project_key=None)
        )
        for model, attr in repoint.RELEASE_KEY_REFS:
            column = via(getattr(model, attr))
            await self.__data.execute(sqlmodel.delete(model).where(column.in_(release_keys)))
        for model, attr in repoint.CYCLE_KEY_REFS:
            column = via(getattr(model, attr))
            await self.__data.execute(sqlmodel.delete(model).where(column.in_(cycle_keys)))
        for model, attr in repoint.PROJECT_KEY_REFS:
            if (model, attr) == (sql.Project, "super_project_key"):
                continue
            column = via(getattr(model, attr))
            await self.__data.execute(sqlmodel.delete(model).where(column == key))
        await self.__data.execute(sqlmodel.delete(sql.Project).where(via(sql.Project.key) == key))

    async def _delete_release_rows(self, release_keys: list[str]) -> None:
        if not release_keys:
            return
        via = sql.validate_instrumented_attribute
        releases = sqlmodel.select(via(sql.Release.project_key), via(sql.Release.version)).where(
            via(sql.Release.key).in_(release_keys)
        )
        identity = sqlalchemy.tuple_(via(sql.Task.project_key), via(sql.Task.version_key))
        await self.__data.execute(sqlmodel.delete(sql.Task).where(identity.in_(releases)))
        for model, attr in repoint.RELEASE_KEY_REFS:
            if model is sql.Release:
                continue
            column = via(getattr(model, attr))
            await self.__data.execute(sqlmodel.delete(model).where(column.in_(release_keys)))
        await self.__data.execute(sqlmodel.delete(sql.Release).where(via(sql.Release.key).in_(release_keys)))

    async def _delete_artifact_rows(self, pks: list[tuple[str, str, str]]) -> None:
        if not pks:
            return
        via = sql.validate_instrumented_attribute
        identity = sqlalchemy.tuple_(
            via(sql.Artifact.project_key), via(sql.Artifact.version), via(sql.Artifact.artifact_path)
        )
        # Chunked to stay inside SQLite's bound-variable limit
        for start in range(0, len(pks), _DELETE_CHUNK):
            chunk = pks[start : start + _DELETE_CHUNK]
            await self.__data.execute(sqlmodel.delete(sql.Artifact).where(identity.in_(chunk)))

    async def _preserved_artifact_facts(
        self, diff: catalogue_diff.CatalogueDiff
    ) -> dict[tuple[str, str, str], ArtifactFacts]:
        pks = [
            (str(add.project_key), str(add.version), str(add.artifact_path))
            for add in diff.adds
            if isinstance(add, catalogue_rows.ArtifactRow)
        ]
        if not pks:
            return {}
        via = sql.validate_instrumented_attribute
        identity = sqlalchemy.tuple_(
            via(sql.Artifact.project_key), via(sql.Artifact.version), via(sql.Artifact.artifact_path)
        )
        facts: dict[tuple[str, str, str], ArtifactFacts] = {}
        for start in range(0, len(pks), _DELETE_CHUNK):
            chunk = pks[start : start + _DELETE_CHUNK]
            rows = (await self.__data.execute(sqlmodel.select(sql.Artifact).where(identity.in_(chunk)))).scalars()
            for row in rows:
                facts[(row.project_key, row.version, row.artifact_path)] = (
                    row.key_fingerprint,
                    row.svn_revision,
                    row.svn_committer,
                    row.signature_sha3_256,
                    row.signature_path,
                )
        return facts

    def _restore_artifact_facts(self, row: sql.Artifact, preserved: dict[tuple[str, str, str], ArtifactFacts]) -> None:
        facts = preserved.get((row.project_key, row.version, row.artifact_path))
        if facts is None:
            return
        fingerprint, svn_revision, svn_committer, signature_sha3, signature_path = facts
        row.svn_revision = svn_revision
        row.svn_committer = svn_committer
        if row.signature_path != signature_path:
            return
        row.key_fingerprint = fingerprint
        row.signature_sha3_256 = signature_sha3

    async def _resolve_super_projects(self, project_keys: list[str]) -> None:
        # A sub-project hangs under the longest project key in its committee that prefixes its own,
        # which is the rule the project creation path applies. The CSV does not carry the column
        if not project_keys:
            return
        self.__data.expire_all()
        candidates_by_committee: dict[str, list[str]] = {}
        for project_key in project_keys:
            project = await self.__data.project(key=project_key).get()
            if project is None:
                raise storage.AccessError(f"Project '{project_key}' could not be reloaded.", status=500)
            committee_key = project.committee_key
            if committee_key is None:
                continue
            if committee_key not in candidates_by_committee:
                siblings = await self.__data.project(committee_key=committee_key).all()
                candidates_by_committee[committee_key] = sorted(
                    (str(sibling.key) for sibling in siblings), key=len, reverse=True
                )
            project.super_project_key = next(
                (
                    key
                    for key in candidates_by_committee[committee_key]
                    if (key != project_key) and project_key.startswith(f"{key}-")
                ),
                None,
            )

    async def _reassign_cycles_for_added_releases(self, diff: catalogue_diff.CatalogueDiff) -> None:
        # An added release lands in the project's default cycle, so resolve it against the version
        # scheme, which also creates any cycle the project lacks
        project_keys = sorted({str(add.project_key) for add in diff.adds if isinstance(add, catalogue_rows.ReleaseRow)})
        if not project_keys:
            return
        await self.__data.flush()
        self.__data.expire_all()
        for project_key in project_keys:
            project = await self.__data.project(key=project_key).get()
            if project is None:
                raise storage.AccessError(f"Project '{project_key}' could not be reloaded.", status=500)
            await cycles.reassign_release_cycles(self.__data, project)

    async def _apply_deletions(self, diff: catalogue_diff.CatalogueDiff) -> list[str]:
        # Children first: a release cascades its artifacts, a project needs its releases gone. Each
        # level goes in one statement per table, the way _delete_project_rows already does it
        await self._delete_artifact_rows(diff.artifact_deletions)
        await self._delete_release_rows(diff.release_deletions)
        orphaned = await self._surviving_sub_projects(diff.project_deletions)
        for project_key in diff.project_deletions:
            await self._delete_project_rows(project_key)
        return orphaned

    async def _surviving_sub_projects(self, project_keys: list[str]) -> list[str]:
        # Deleting a project clears the super pointer of every project beneath it, including the
        # ones that are not being deleted, so they have to be given a new one afterwards
        if not project_keys:
            return []
        via = sql.validate_instrumented_attribute
        rows = (
            await self.__data.execute(
                sqlmodel.select(via(sql.Project.key)).where(via(sql.Project.super_project_key).in_(project_keys))
            )
        ).all()
        return [row[0] for row in rows if row[0] not in set(project_keys)]

    async def import_catalogue_csvs(
        self,
        rows_by_table: dict[str, list[dict[str, str]]],
        committee_key: str,
        mode: catalogue_diff.Mode,
        previewed: str | None = None,
    ) -> catalogue_diff.CatalogueDiff:
        # Recompute the diff against a snapshot taken inside this transaction, under the write lock
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            snapshot = await catalogue_import.build_snapshot(self.__data, committee_key)
            diff = catalogue_diff.classify(rows_by_table, snapshot, committee_key, mode)
            if (previewed is not None) and (catalogue_diff.fingerprint(diff) != previewed):
                # The catalogue moved since the preview, so this would write something the admin
                # has not seen. The watcher catalogues releases while the page is open
                raise catalogue_import.StaleError(committee_key)
            await self._apply_diff(diff)
            # A committee-wide import moves projects and releases around, so a full rebuild - but
            # only when it changed something, since a conflict-only or no-op import leaves the site as-is
            if any(diff.counts[change] for change in ("add", "release_repoint", "artifact_repoint", "delete")):
                await catalog_site.queue_full_regeneration(self.__data, self.__asf_uid)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self._audit_import(diff, committee_key, mode)
        return diff

    async def _apply_diff(self, diff: catalogue_diff.CatalogueDiff) -> None:
        await self.__data.execute(sqlalchemy.text("PRAGMA defer_foreign_keys=ON"))
        preserved = await self._preserved_artifact_facts(diff)
        # Deletions run first, so the committee is cleared before the files are re-added and a row
        # can reuse a key it has just released. A deleted project leaves its surviving sub-projects
        # with no super pointer, and they hang under whatever the files put back in its place
        orphaned = await self._apply_deletions(diff)
        # Adds in FK order: projects, then releases, then artifacts
        for add in diff.adds:
            if isinstance(add, catalogue_rows.ProjectRow):
                self.__data.add(add.to_sql())
        await self.__data.flush()
        added = [str(add.key) for add in diff.adds if isinstance(add, catalogue_rows.ProjectRow)]
        await self._resolve_super_projects(added + orphaned)
        for add in diff.adds:
            if isinstance(add, catalogue_rows.ReleaseRow):
                self.__data.add(add.to_sql())
        await self.__data.flush()
        for add in diff.adds:
            if isinstance(add, catalogue_rows.ArtifactRow):
                row = add.to_sql()
                self._restore_artifact_facts(row, preserved)
                self.__data.add(row)
        await self._reassign_cycles_for_added_releases(diff)
        # Artifacts repoint first: a repointed release takes its artifacts by project and version,
        # so an artifact the file sends elsewhere has to leave before the release takes it along
        for artifact_repoint in diff.artifact_repoints:
            await self._repoint_one_artifact(artifact_repoint)
        for release_repoint in diff.release_repoints:
            await self._repoint_one_release(release_repoint)
        await self._assert_fk_integrity()

    def _audit_import(self, diff: catalogue_diff.CatalogueDiff, committee_key: str, mode: catalogue_diff.Mode) -> None:
        counts = diff.counts
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            committee_key=committee_key,
            mode=str(mode),
            added=counts["add"],
            releases_repointed=counts["release_repoint"],
            artifacts_repointed=counts["artifact_repoint"],
            deleted=counts["delete"],
            conflicts=counts["conflict"],
        )

    async def _repoint_one_release(self, release_repoint: catalogue_diff.ReleaseRepoint) -> None:
        await self._repoint_release_rows(
            release_repoint.key,
            release_repoint.from_project,
            str(release_repoint.row.version),
            release_repoint.to_project,
        )

    async def _repoint_release_rows(self, old_key: str, from_project: str, version: str, to_project: str) -> None:
        pending = await (
            self.__data.task(
                project_key=from_project,
                version_key=version,
                status_in=[sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE],
            )
            .limit(1)
            .get()
        )
        if pending is not None:
            raise storage.AccessError(
                f"Release '{old_key}' has queued or active tasks; wait for them before moving it.", status=409
            )
        via = sql.validate_instrumented_attribute
        new_key = f"{to_project}-{version}"
        await self.__data.execute(
            sqlmodel.update(sql.Task)
            .where(via(sql.Task.project_key) == from_project, via(sql.Task.version_key) == version)
            .values(project_key=to_project)
        )
        await self.__data.execute(
            sqlmodel.update(sql.Artifact)
            .where(via(sql.Artifact.project_key) == from_project)
            .where(via(sql.Artifact.version) == version)
            .values(release_key=new_key, project_key=to_project)
        )
        await self.__data.execute(
            sqlmodel.update(sql.LifecycleEvent)
            .where(via(sql.LifecycleEvent.version_key) == old_key)
            .values(version_key=new_key, project_key=to_project)
        )
        # Other release-key children re-point to the new key
        for model, attr in repoint.RELEASE_KEY_REFS:
            if model in (sql.Release, sql.Artifact, sql.LifecycleEvent):
                continue
            column = via(getattr(model, attr))
            await self.__data.execute(sqlmodel.update(model).where(column == old_key).values(**{attr: new_key}))
        await self.__data.execute(
            sqlmodel.update(sql.Release)
            .where(via(sql.Release.key) == old_key)
            .values(key=new_key, project_key=to_project)
        )
        # Resolve the repointed release's cycle against the target's scheme, then align its events
        self.__data.expire_all()
        target_project = await self.__data.project(key=to_project).get()
        if target_project is None:
            raise storage.AccessError("The repoint target could not be reloaded.", status=500)
        await cycles.reassign_release_cycles(self.__data, target_project)
        repointed_release = await self.__data.get(sql.Release, new_key)
        if repointed_release is None:
            raise storage.AccessError("The repointed release could not be reloaded.", status=500)
        await self.__data.execute(
            sqlmodel.update(sql.LifecycleEvent)
            .where(via(sql.LifecycleEvent.version_key) == new_key)
            .values(cycle_key=repointed_release.cycle_key)
        )

    async def _repoint_one_artifact(self, artifact_repoint: catalogue_diff.ArtifactRepoint) -> None:
        via = sql.validate_instrumented_attribute
        old_project, old_version, old_path = artifact_repoint.from_pk
        row = artifact_repoint.to_row
        await self.__data.execute(
            sqlmodel.update(sql.Artifact)
            .where(via(sql.Artifact.project_key) == old_project)
            .where(via(sql.Artifact.version) == old_version)
            .where(via(sql.Artifact.artifact_path) == old_path)
            .values(
                project_key=str(row.project_key),
                version=str(row.version),
                release_key=row.release_key,
            )
        )

    async def _collisions(self, source_key: str, target_key: str) -> list[repoint.Collision]:
        via = sql.validate_instrumented_attribute
        collisions: list[repoint.Collision] = []
        source_releases = await self.__data.release(project_key=source_key).all()
        for release in source_releases:
            candidate = f"{target_key}-{release.version}"
            if await self.__data.get(sql.Release, candidate) is not None:
                collisions.append(repoint.Collision(kind="release", key=candidate))
        source_artifacts = (
            (
                await self.__data.execute(
                    sqlmodel.select(sql.Artifact).where(via(sql.Artifact.project_key) == source_key)
                )
            )
            .scalars()
            .all()
        )
        for artifact in source_artifacts:
            existing = await self.__data.get(sql.Artifact, (target_key, artifact.version, artifact.artifact_path))
            if existing is not None:
                collisions.append(repoint.Collision(kind="artifact", key=artifact.artifact_path))
        return collisions

    async def _repoint(self, old_key: str, new_key: str) -> None:
        # Foreign key checks deferred to commit while parent and child keys are rewritten
        await self.__data.execute(sqlalchemy.text("PRAGMA defer_foreign_keys=ON"))
        via = sql.validate_instrumented_attribute
        release_keys = await self._release_keys(old_key)
        cycle_keys = await self._cycle_keys(old_key)

        # The project key itself
        await self.__data.execute(
            sqlmodel.update(sql.Project).where(via(sql.Project.key) == old_key).values(key=new_key)
        )
        # Columns that hold the project key verbatim
        for model, attr in repoint.PROJECT_KEY_REFS:
            column = via(getattr(model, attr))
            await self.__data.execute(sqlmodel.update(model).where(column == old_key).values(**{attr: new_key}))
        # Columns that hold a release key, scoped to this project's own keys (never a sibling
        # sharing the prefix)
        await self._rewrite_prefix(repoint.RELEASE_KEY_REFS, release_keys, old_key, new_key)
        # Columns that hold a cycle key
        await self._rewrite_prefix(repoint.CYCLE_KEY_REFS, cycle_keys, old_key, new_key)

    async def _rewrite_prefix(
        self, refs: list[tuple[type[sqlmodel.SQLModel], str]], keys: list[str], old_key: str, new_key: str
    ) -> None:
        if not keys:
            return
        via = sql.validate_instrumented_attribute
        # The suffix starts one past "{old_key}-", and SQLite substr is 1-based
        suffix_start = len(old_key) + 2
        for model, attr in refs:
            column = via(getattr(model, attr))
            rewritten = sqlalchemy.literal(f"{new_key}-").op("||")(sqlalchemy.func.substr(column, suffix_start))
            await self.__data.execute(sqlmodel.update(model).where(column.in_(keys)).values(**{attr: rewritten}))

    async def _release_keys(self, project_key: str) -> list[str]:
        via = sql.validate_instrumented_attribute
        result = await self.__data.execute(
            sqlmodel.select(via(sql.Release.key)).where(via(sql.Release.project_key) == project_key)
        )
        return list(result.scalars().all())

    async def _cycle_keys(self, project_key: str) -> list[str]:
        via = sql.validate_instrumented_attribute
        result = await self.__data.execute(
            sqlmodel.select(via(sql.ProjectCycle.cycle_key)).where(via(sql.ProjectCycle.project_key) == project_key)
        )
        return list(result.scalars().all())

    async def _ensure_catalog_only(self, project_key: str) -> None:
        # A live project also carries revisions and release file-state, whose keys this page
        # does not re-point
        via = sql.validate_instrumented_attribute
        release_keys = await self._release_keys(project_key)
        if not release_keys:
            return
        result = await self.__data.execute(
            sqlmodel.select(sqlalchemy.func.count())
            .select_from(sql.Revision)
            .where(via(sql.Revision.release_key).in_(release_keys))
        )
        if int(result.scalar() or 0) > 0:
            raise storage.AccessError(
                f"Project '{project_key}' has live release-workflow data (revisions); "
                "this page corrects catalogued projects only.",
                status=409,
            )

    async def _ensure_release_catalog_only(self, release_key: str) -> None:
        # A live release also carries revisions and file-state, whose keys this page does not
        # re-point, so we only move a release that has none
        via = sql.validate_instrumented_attribute
        result = await self.__data.execute(
            sqlmodel.select(sqlalchemy.func.count())
            .select_from(sql.Revision)
            .where(via(sql.Revision.release_key) == release_key)
        )
        if int(result.scalar() or 0) > 0:
            raise storage.AccessError(
                f"Release '{release_key}' has live release-workflow data (revisions); "
                "this page moves catalogued releases only.",
                status=409,
            )

    async def _artifact_row(self, release_key: str, artifact_path: str) -> tuple[sql.Release, sql.Artifact]:
        release = await self.__data.get(sql.Release, release_key)
        if release is None:
            raise storage.AccessError(f"Release '{release_key}' not found.", status=404)
        row = await self.__data.get(sql.Artifact, (release.project_key, release.version, artifact_path))
        if (row is None) or (row.release_key != release_key):
            raise storage.AccessError(f"Artifact '{artifact_path}' not found in {release_key}.", status=404)
        return release, row

    async def _dist_move_subject(self, release_key: str, target: str) -> _DistMoveSubject:
        # Plain values rather than rows, since the read is let go before SVN is touched
        release = await self.__data.get(sql.Release, release_key)
        if release is None:
            raise storage.AccessError(f"Release '{release_key}' not found.", status=404)
        # Once announced, the email's links point at where the files are now
        if release.phase is not sql.ReleasePhase.RELEASE_PREVIEW:
            raise storage.AccessError("Only a published release that isn't announced yet can move on dist.", status=409)
        project = await self.__data.project(key=release.project_key, _committee=True).get()
        if (project is None) or (project.committee is None):
            raise storage.AccessError(f"Release '{release_key}' has no committee.", status=409)
        rows = await self.__data.artifact(release_key=release_key, _unannounced=True).all()
        directories = {row.download_path_suffix for row in rows}
        if len(directories) != 1:
            raise storage.AccessError(
                f"The files are recorded in {len(directories)} directories; relocate them into one first.", status=409
            )
        source = directories.pop()
        if not source:
            raise storage.AccessError("The files are recorded at the dist root, which can't be moved.", status=409)
        base = str(paths.committee_dist_relpath(project.committee))
        if (target != base) and (not target.startswith(f"{base}/")):
            raise storage.AccessError(f"The new directory has to be under {base}.", status=400)
        if target == source:
            raise storage.AccessError("The files are already in that directory.", status=400)
        recorded = sorted(
            {
                path
                for row in rows
                for path in (row.artifact_path, row.signature_path, row.checksum_path, row.sbom_path)
                if path
            }
        )
        return _DistMoveSubject(
            committee_key=str(project.committee.key), committee_dir=base, source=source, recorded=recorded
        )

    async def _relocate_release_rows(self, release_key: str, source: str, target: str) -> None:
        # Only rows still recorded at the source follow, in case one changed while SVN committed
        await self.__data.begin_immediate()
        self.__data.expire_all()
        try:
            release = await self.__data.get(sql.Release, release_key)
            if release is None:
                raise storage.AccessError(f"Release '{release_key}' not found.", status=404)
            rows = await self.__data.artifact(release_key=release_key, _unannounced=True).all()
            for row in rows:
                if row.download_path_suffix == source:
                    row.download_path_suffix = target
            await self.__data.flush()
            await self._follow_relocated_publication(release)
            await catalog_site.queue_regeneration(self.__data, self.__asf_uid, release.project_key)
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise

    async def _follow_relocated_publication(self, release: sql.Release) -> None:
        # A release ATR has published but not yet announced builds its announcement from its own
        # download path suffix. Once every file it published has been relocated to the one
        # directory, the release follows, so the announcement points to where the files are
        if release.phase is sql.ReleasePhase.RELEASE:
            return
        rows = await self.__data.artifact(release_key=release.key, managed=True, _unannounced=True).all()
        project = await self.__data.project(key=release.project_key, _committee=True).get()
        if (not rows) or (project is None) or (project.committee is None):
            return
        try:
            suffix = release_writer.recorded_download_path_suffix(project.committee, rows)
        except ValueError:
            # Part way through a move, or somewhere the release's suffix can't describe
            return
        release.download_path_suffix = str(suffix) if (suffix is not None) else ""

    async def _catalogue_release_like(self, source: sql.Release, project: sql.Project) -> sql.Release:
        # The same shape the dist watcher catalogues a release in, dated and archived as the source was
        try:
            cycle_name = cycles.cycle_name_for_version(project, source.version)
        except ValueError:
            cycle_name = cycles.DEFAULT_CYCLE
        cycle_key = f"{project.key}-{cycle_name}"
        if not await self.__data.project_cycle(cycle_key=cycle_key).get():
            self.__data.add(sql.ProjectCycle(cycle_key=cycle_key, cycle=cycle_name, project_key=project.key, lts=False))
        target = sql.Release(
            key=f"{project.key}-{source.version}",
            phase=sql.ReleasePhase.RELEASE,
            created=source.created,
            released=source.released,
            project_key=project.key,
            cycle_key=cycle_key,
            version=source.version,
            is_archived=source.is_archived,
            archived=source.archived,
        )
        self.__data.add(target)
        # The release row has to save before the event's foreign key is checked
        await self.__data.flush()
        self.__data.add(
            sql.LifecycleEvent(
                project_key=project.key,
                cycle_key=cycle_key,
                version_key=target.key,
                event=sql.LifecycleEventType.RELEASE,
                effective=source.released or source.created,
            )
        )
        if source.archived is not None:
            self.__data.add(
                sql.LifecycleEvent(
                    project_key=project.key,
                    cycle_key=cycle_key,
                    version_key=target.key,
                    event=sql.LifecycleEventType.ARCHIVE,
                    effective=source.archived,
                )
            )
        return target

    async def _drop_release_if_empty(self, release_key: str) -> bool:
        # A release with no artifact rows left goes, lifecycle trail included. One with revisions
        # is a workflow release and stays whatever it holds
        via = sql.validate_instrumented_attribute
        for model in (sql.Artifact, sql.Revision):
            held = await self.__data.execute(
                sqlmodel.select(sqlalchemy.func.count()).select_from(model).where(via(model.release_key) == release_key)
            )
            if int(held.scalar() or 0) > 0:
                return False
        event_ids = sqlmodel.select(via(sql.LifecycleEvent.id)).where(
            via(sql.LifecycleEvent.version_key) == release_key
        )
        await self.__data.execute(
            sqlmodel.delete(sql.LifecycleEvent).where(via(sql.LifecycleEvent.target_event_id).in_(event_ids))
        )
        await self.__data.execute(
            sqlmodel.delete(sql.LifecycleEvent).where(via(sql.LifecycleEvent.version_key) == release_key)
        )
        await self.__data.execute(sqlmodel.delete(sql.Release).where(via(sql.Release.key) == release_key))
        return True

    async def _assert_fk_integrity(self) -> None:
        # Flush pending ORM work, then check for dangling references before commit
        await self.__data.flush()
        result = await self.__data.execute(sqlalchemy.text("PRAGMA foreign_key_check"))
        violations = result.fetchall()
        if violations:
            tables = ", ".join(sorted({str(row[0]) for row in violations}))
            raise storage.AccessError(
                f"Correction aborted: it would leave dangling references in {tables}.", status=500
            )


async def _directory_move_plan(root_url: str, source: str, target: str, base_revision: int) -> _DistMovePlan:
    # The whole directory goes, files ATR didn't record included, as a hand svn mv would take it
    listed = await _listed_files(root_url, source, base_revision)
    if not listed:
        raise storage.AccessError(f"Nothing is in {source} on dist.", status=409)
    if await svn.path_exists(f"{root_url}/{target}", base_revision):
        raise storage.AccessError(f"{target} already exists on dist, so move the files instead.", status=409)
    make_dirs = await _missing_dirs(root_url, target.rpartition("/")[0], base_revision)
    return _DistMovePlan(make_dirs=make_dirs, moves=[(source, target)], remove=[], files=len(listed))


def _emptied_source(source: str, target: str, committee_dir: str, listed: set[str], recorded: list[str]) -> list[str]:
    # The source goes once the move leaves it with no files, so dist isn't left with an empty
    # directory. The listing is from the pinned revision, and svn refuses the rm out of date if
    # anything lands in the source after it. Never the committee's own directory or anything
    # outside it, and never a source the files are moving into a subdirectory of
    if listed - set(recorded):
        return []
    if not source.startswith(f"{committee_dir}/"):
        return []
    if (target == source) or target.startswith(f"{source}/"):
        return []
    return [source]


async def _file_move_plan(
    root_url: str, source: str, target: str, committee_dir: str, recorded: list[str], base_revision: int
) -> _DistMovePlan:
    # Only the files the rows record move, into a target that may already hold other files
    listed = set(await _listed_files(root_url, source, base_revision))
    absent = [path for path in recorded if path not in listed]
    if absent:
        raise storage.AccessError(f"Not in {source} on dist: {', '.join(absent)}.", status=409)
    taken = set(await _listed_files(root_url, target, base_revision))
    clashes = [path for path in recorded if path in taken]
    if clashes:
        raise storage.AccessError(f"Already in {target} on dist: {', '.join(clashes)}.", status=409)
    make_dirs = await _missing_dirs(root_url, target, base_revision)
    make_dirs.extend(_nested_dirs(target, recorded, taken))
    moves = [(f"{source}/{path}", f"{target}/{path}") for path in recorded]
    remove = _emptied_source(source, target, committee_dir, listed, recorded)
    return _DistMovePlan(make_dirs=make_dirs, moves=moves, remove=remove, files=len(moves))


async def _listed_files(root_url: str, rel_path: str, base_revision: int) -> list[str]:
    # A directory that isn't there lists as empty, while any other failure still raises
    try:
        return await svn.list_files(f"{root_url}/{rel_path}", base_revision)
    except svn.CommandExecutionError as exc:
        if svn.path_missing_error(exc):
            return []
        raise


async def _missing_dirs(root_url: str, rel_path: str, base_revision: int) -> list[str]:
    # The directories from rel_path upwards that don't exist yet, parents first, as svnmucc
    # mkdir won't create a parent for us
    missing: list[str] = []
    current = rel_path
    while current and (not await svn.path_exists(f"{root_url}/{current}", base_revision)):
        missing.append(current)
        current = current.rpartition("/")[0]
    return list(reversed(missing))


def _nested_dirs(target: str, recorded: list[str], taken: set[str]) -> list[str]:
    # A recorded file in a subdirectory needs that directory inside the target first, unless a
    # file already there shows it exists
    needed = set().union(*(_parent_dirs(path) for path in recorded))
    existing = set().union(*(_parent_dirs(path) for path in taken))
    return [f"{target}/{d}" for d in sorted(needed - existing, key=lambda d: (d.count("/"), d))]


def _parent_dirs(path: str) -> set[str]:
    parts = path.split("/")[:-1]
    return {"/".join(parts[:depth]) for depth in range(1, len(parts) + 1)}
