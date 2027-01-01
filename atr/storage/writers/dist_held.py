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

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import sqlalchemy

import atr.db as db
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage as storage

if TYPE_CHECKING:
    from collections.abc import Sequence

    import atr.storage.writers.release as release


class CommitteeMember:
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsCommitteeMember,
        data: db.Session,
        committee_key: str,
    ):
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        self.__committee_key = committee_key
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid

    async def add_remap(
        self, area: str, subproject: str | None, project_key: safe.ProjectKey, versions: Sequence[str]
    ) -> None:
        # The dist watcher rule that sends the name's later releases to one of the committee's own
        # projects. Rules are otherwise the admins' to write, so this is only for a name the
        # committee has releases waiting under
        waiting = await self.__data.dist_held_release(
            area=area, subproject=subproject, committee_key=self.__committee_key
        ).all()
        if not waiting:
            raise storage.AccessError(f"{self.__committee_key} has nothing waiting under that name", status=403)
        admin = await self.__admin(project_key)
        await admin.dist_held.add_remap(area, subproject, project_key, versions)

    async def catalogue(
        self,
        held_id: int,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        artifacts: Sequence[release.ArtifactInput],
    ) -> str | None:
        # File one of the releases waiting on the committee under one of its own projects, as the
        # admins' catalogue does it
        error = storage.AccessError(f"Uncatalogued release {held_id} not found", status=404)
        row = await self.__data.dist_held_release(id=held_id).demand(error)
        if row.committee_key != self.__committee_key:
            raise storage.AccessError(f"Uncatalogued release {held_id} is not waiting on this committee", status=403)
        admin = await self.__admin(project_key)
        return await admin.dist_held.catalogue(held_id, project_key, version_key, artifacts)

    async def disown(self, area: str, subproject: str | None) -> int:
        # The committee says the name's waiting releases aren't theirs, which hands them to the
        # admins. Only rows this committee was asked about are touched
        rows = await self.__data.dist_held_release(
            area=area, subproject=subproject, committee_key=self.__committee_key
        ).all()
        for row in rows:
            row.committee_key = None
            self.__data.add(row)
        try:
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        if rows:
            self.__write_as.append_to_audit_log(
                asf_uid=self.__asf_uid,
                action="disown",
                committee_key=self.__committee_key,
                area=area,
                subproject=subproject,
                disowned=len(rows),
            )
        return len(rows)

    async def __admin(self, project_key: safe.ProjectKey) -> storage.WriteAsFoundationAdmin:
        # Filing uses the admins' writers, each of which names the project filed under. A member
        # reaches them only through here, which demands the project is the committee's own. The
        # callers check that the releases are the committee's first
        error = storage.AccessError(f"Project {project_key} not found", status=404)
        project = await self.__data.project(key=str(project_key)).demand(error)
        if project.committee_key != self.__committee_key:
            raise storage.AccessError(f"Project {project_key} is not one of {self.__committee_key}'s", status=403)
        return storage.WriteAsFoundationAdmin(self.__write, self.__data)


class FoundationAdmin:
    def __init__(self, write: storage.Write, write_as: storage.WriteAsFoundationAdmin, data: db.Session):
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid

    async def add_remap(
        self, area: str, subproject: str | None, project_key: safe.ProjectKey, versions: Sequence[str]
    ) -> None:
        # The dist watcher rule that sends the name's later releases to the project its waiting
        # ones were filed under. Its note says which versions were filed, who by and when
        today = datetime.datetime.now(datetime.UTC).date().isoformat()
        note = f"Uncatalogued releases {', '.join(versions)} filed by {self.__asf_uid} on {today}"
        await self.__write_as.dist_rule.add(
            kind=sql.DistRuleKind.PROJECT_REMAP,
            committee=area,
            subproject=subproject,
            pattern=None,
            target=str(project_key),
            note=note,
        )

    async def catalogue(
        self,
        held_id: int,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        artifacts: Sequence[release.ArtifactInput],
    ) -> str | None:
        # File one waiting release: catalogue it under the project, archive it where it has left
        # dist, and drop its row. The three writes are separate, so a filing that failed part way
        # is finished by filing again: a release the project has with these artifacts is taken as
        # catalogued already. Returns the reason when a step fails, and the row is left waiting
        error = storage.AccessError(f"Uncatalogued release {held_id} not found", status=404)
        row = await self.__data.dist_held_release(id=held_id).demand(error)
        existing = await self.__data.release(project_key=str(project_key), version=str(version_key)).get()
        filed = (existing is not None) and await self.__has(existing, artifacts)
        archived = filed and (existing is not None) and existing.is_archived
        if not filed:
            failure = await self.__write_as.release.catalogue_release(project_key, version_key, row.released, artifacts)
            if failure is not None:
                return failure
        # Queued on every filing, so one that failed after cataloguing still gets its check. A
        # release that has left dist has nothing there left to check
        if row.archived is None:
            await self.__write_as.checks.dist_queue(project_key, version_key)
        if (row.archived is not None) and (not archived) and await self.__may_archive(existing, row):
            failure = await self.__write_as.release.archive(project_key, version_key, row.archived)
            if failure is not None:
                return failure
        await self.catalogued(held_id, str(project_key))
        return None

    async def catalogued(self, held_id: int, project_key: str) -> None:
        # Drop the row of a release its project has, whether by filing or by the dist watcher
        # cataloguing a later commit. The audit log keeps where it went
        error = storage.AccessError(f"Uncatalogued release {held_id} not found", status=404)
        row = await self.__data.dist_held_release(id=held_id).demand(error)
        await self.__data.delete(row)
        try:
            await self.__data.commit()
        except Exception:
            # The dist watcher carries on with the same session
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            action="catalogued",
            held_id=held_id,
            area=row.area,
            subproject=row.subproject,
            version=row.version,
            project_key=project_key,
        )

    async def hold(
        self,
        area: str,
        subproject: str | None,
        version: str,
        files: list[str],
        released: datetime.datetime,
        revision: int | None = None,
        committer: str | None = None,
    ) -> sql.DistHeldRelease:
        # One row per release, whatever spelling of the version a commit writes. A later commit
        # publishing more of a release still waiting joins its files to the row and clears its
        # archived date, the release being on dist again. A new row goes to the area's own
        # committee to review where there is one, unless that committee has said the name isn't
        # theirs and its earlier releases are still waiting on the admins
        row = await self.__row(area, subproject, version)
        commits = _commits(files, revision, committer)
        if row is None:
            owner = await self.__data.committee(key=area).get()
            disowned = await self.__data.dist_held_release(area=area, subproject=subproject, committee_key=None).all()
            row = sql.DistHeldRelease(
                area=area,
                committee_key=owner.key if ((owner is not None) and (not disowned)) else None,
                subproject=subproject,
                version=version,
                files=sorted(set(files)),
                commits=commits,
                released=released,
            )
        else:
            row.files = sorted({*row.files, *files})
            # A file published again is put down to the later commit
            row.commits = {**row.commits, **commits}
            row.archived = None
        self.__data.add(row)
        try:
            await self.__data.commit()
        except Exception:
            # The dist watcher carries on with the same session after a failed hold
            await self.__data.rollback()
            raise
        await self.__data.refresh(row)
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            action="hold",
            held_id=row.id,
            area=area,
            subproject=subproject,
            version=version,
        )
        return row

    async def join(
        self,
        area: str,
        subproject: str | None,
        version: str,
        files: list[str],
        revision: int | None = None,
        committer: str | None = None,
    ) -> bool:
        # Add files to the release's row where it has one, and say whether it had one
        row = await self.__row(area, subproject, version)
        if row is None:
            return False
        row.files = sorted({*row.files, *files})
        row.commits = {**row.commits, **_commits(files, revision, committer)}
        self.__data.add(row)
        try:
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        return True

    async def left_dist(self, held_id: int, when: datetime.datetime) -> None:
        # The release has left dist: its last source has gone, or with no source its last
        # artifact. It keeps waiting, since an archived release belongs in the catalogue as much
        # as a current one
        error = storage.AccessError(f"Uncatalogued release {held_id} not found", status=404)
        row = await self.__data.dist_held_release(id=held_id).demand(error)
        row.archived = when
        self.__data.add(row)
        try:
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            action="left_dist",
            held_id=held_id,
            area=row.area,
            subproject=row.subproject,
            version=row.version,
            archived=when.isoformat(),
        )

    async def __has(self, existing: sql.Release, artifacts: Sequence[release.ArtifactInput]) -> bool:
        # Whether a release in the catalogue is the one these artifacts make up
        if (existing.phase != sql.ReleasePhase.RELEASE) or (not artifacts):
            return False
        rows = await self.__data.artifact(release_key=existing.key, _unannounced=True).all()
        return {artifact.artifact_path for artifact in artifacts} <= {row.artifact_path for row in rows}

    async def __may_archive(self, existing: sql.Release | None, row: sql.DistHeldRelease) -> bool:
        if existing is None:
            return True
        artifacts = await self.__data.artifact(release_key=existing.key, _unannounced=True).all()
        recorded = {
            (f"{artifact.download_path_suffix}/{artifact.artifact_path}", artifact.svn_revision)
            for artifact in artifacts
        }
        return recorded <= {(path, row.commits.get(path, {}).get("revision")) for path in row.files}

    async def __row(self, area: str, subproject: str | None, version: str) -> sql.DistHeldRelease | None:
        # The release's row under any spelling of its version
        via = sql.validate_instrumented_attribute
        return await (
            self.__data.dist_held_release(area=area, subproject=subproject)
            .where(sqlalchemy.func.lower(via(sql.DistHeldRelease.version)) == version.lower())
            .order_by(via(sql.DistHeldRelease.id))
            .limit(1)
            .get()
        )


def _commits(files: list[str], revision: int | None, committer: str | None) -> dict[str, dict[str, int | str]]:
    # The commit each of the files came in with, leaving out what the watcher didn't see
    commit: dict[str, int | str] = {}
    if revision is not None:
        commit["revision"] = revision
    if committer is not None:
        commit["committer"] = committer
    return {path: commit for path in files} if commit else {}
