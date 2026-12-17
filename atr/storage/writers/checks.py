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

import dataclasses
import datetime
from typing import TYPE_CHECKING, Any

import sqlmodel

import atr.catalog_site as catalog_site
import atr.constants as constants
import atr.db as db
import atr.models.args as args
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.validation as validation
import atr.storage as storage

if TYPE_CHECKING:
    from collections.abc import Sequence


@dataclasses.dataclass(frozen=True)
class DistResult:
    # One finding from checking the files of a release ATR didn't publish, as they were on dist
    checker: str
    primary_rel_path: str
    status: sql.CheckResultStatus
    message: str
    data: dict[str, Any]


@dataclasses.dataclass(frozen=True)
class DistArtifactFacts:
    # What checking an artifact found beside it on dist: its signature and checksum files, and
    # the key and hash of a signature that verified. None where there was nothing to find
    artifact_path: str
    signature_path: str | None
    checksum_path: str | None
    key_fingerprint: str | None
    signature_sha3_256: str | None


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


class CommitteeMember(CommitteeParticipant):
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

    async def ignore_add(
        self,
        project_key: safe.ProjectKey,
        release_glob: str | None = None,
        revision_number: safe.RevisionNumber | None = None,
        checker_glob: str | None = None,
        primary_rel_path_glob: str | None = None,
        member_rel_path_glob: str | None = None,
        status: sql.CheckResultStatusIgnore | None = None,
        message_glob: str | None = None,
    ) -> None:
        await self.__validate_project_in_committee(str(project_key))
        _validate_ignore_patterns(
            release_glob,
            checker_glob,
            primary_rel_path_glob,
            member_rel_path_glob,
            message_glob,
        )
        cri = sql.CheckResultIgnore(
            asf_uid=self.__asf_uid,
            created=datetime.datetime.now(datetime.UTC),
            project_key=str(project_key),
            release_glob=release_glob,
            revision_number=str(revision_number) if revision_number is not None else None,
            checker_glob=checker_glob,
            primary_rel_path_glob=primary_rel_path_glob,
            member_rel_path_glob=member_rel_path_glob,
            status=status,
            message_glob=message_glob,
        )
        self.__data.add(cri)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            cri=cri.model_dump_json(exclude_none=True),
        )

    async def ignore_delete(self, id: int) -> None:
        cri = await self.__data.get(sql.CheckResultIgnore, id)
        if cri is None:
            raise storage.AccessError(f"Ignore {id} not found", status=404)
        await self.__validate_project_in_committee(cri.project_key)
        via = sql.validate_instrumented_attribute
        await self.__data.execute(sqlmodel.delete(sql.CheckResultIgnore).where(via(sql.CheckResultIgnore.id) == id))
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            ignore_id=id,
        )

    async def ignore_update(
        self,
        id: int,
        release_glob: str | None = None,
        revision_number: safe.RevisionNumber | None = None,
        checker_glob: str | None = None,
        primary_rel_path_glob: str | None = None,
        member_rel_path_glob: str | None = None,
        status: sql.CheckResultStatusIgnore | None = None,
        message_glob: str | None = None,
    ) -> None:
        cri = await self.__data.get(sql.CheckResultIgnore, id)
        if cri is None:
            raise storage.AccessError(f"Ignore {id} not found", status=404)
        await self.__validate_project_in_committee(cri.project_key)
        _validate_ignore_patterns(
            release_glob,
            checker_glob,
            primary_rel_path_glob,
            member_rel_path_glob,
            message_glob,
        )
        # The updating ASF UID is now responsible for the whole ignore
        cri.asf_uid = self.__asf_uid
        cri.release_glob = release_glob
        cri.revision_number = str(revision_number) if revision_number is not None else None
        cri.checker_glob = checker_glob
        cri.primary_rel_path_glob = primary_rel_path_glob
        cri.member_rel_path_glob = member_rel_path_glob
        cri.status = status
        cri.message_glob = message_glob
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            cri=cri.model_dump_json(exclude_none=True),
        )

    async def __validate_project_in_committee(self, project_key: str) -> None:
        project = await self.__data.project(project_key, _committee=True).get()
        if project is None:
            raise storage.AccessError(f"Project {project_key} not found", status=404)
        if project.committee_key != self.__committee_key:
            raise storage.AccessError(f"Project {project_key} is not in committee {self.__committee_key}", status=403)
        storage.ensure_project_active(project)


class FoundationAdmin(FoundationCommitter):
    def __init__(self, write: storage.Write, write_as: storage.WriteAsFoundationAdmin, data: db.Session):
        super().__init__(write, write_as, data)
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid

    async def dist_queue(self, project_key: safe.ProjectKey, version_key: safe.VersionKey) -> None:
        # Check a release published to dist outside ATR. A check still waiting covers it already
        waiting = (
            await self.__data.task(
                task_type=sql.TaskType.DIST_CHECK,
                status=sql.TaskStatus.QUEUED,
                project_key=str(project_key),
                version_key=str(version_key),
            )
            .limit(1)
            .get()
        )
        if waiting is not None:
            return
        self.__data.add(
            sql.Task(
                task_type=sql.TaskType.DIST_CHECK,
                task_args=args.DistCheck(project_key=project_key, version_key=version_key).model_dump(),
                asf_uid=constants.SYSTEM_SERVICE_UID,
                project_key=str(project_key),
                version_key=str(version_key),
            )
        )
        try:
            await self.__data.commit()
        except Exception:
            # The dist watcher carries on with the same session
            await self.__data.rollback()
            raise

    async def dist_record(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        checker_version: str,
        results: Sequence[DistResult],
        facts: Sequence[DistArtifactFacts],
        checked: datetime.datetime | None = None,
    ) -> None:
        # The results of checking a release ATR didn't publish replace those of any earlier check.
        # They have no revision, since ATR never held the files, and nothing else records results
        # without one
        error = storage.AccessError(f"Release {project_key} {version_key} not found", status=404)
        release = await self.__data.release(
            project_key=str(project_key), version=str(version_key), _project=False, _committee=False
        ).demand(error)
        via = sql.validate_instrumented_attribute
        await self.__data.execute(
            sqlmodel.delete(sql.CheckResult).where(
                via(sql.CheckResult.release_key) == release.key, via(sql.CheckResult.revision_number).is_(None)
            )
        )
        # Results checked elsewhere and brought in later keep the time they were checked
        created = checked or datetime.datetime.now(datetime.UTC)
        for result in results:
            self.__data.add(
                sql.CheckResult(
                    release_key=release.key,
                    revision_number=None,
                    checker=result.checker,
                    checker_version=checker_version,
                    primary_rel_path=result.primary_rel_path,
                    created=created,
                    status=result.status,
                    message=result.message,
                    data=result.data,
                )
            )
        for artifact_facts in facts:
            await self.__dist_facts(release, artifact_facts)
        # The static catalogue shows these results too
        await catalog_site.queue_regeneration(self.__data, self.__asf_uid, release.project_key)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version=str(version_key),
            results=len(results),
            artifacts=len(facts),
        )

    async def __dist_facts(self, release: sql.Release, facts: DistArtifactFacts) -> None:
        # A check only fills in what the artifact's row doesn't have yet, and never clears or
        # replaces what it does
        artifact = await self.__data.artifact(
            release_key=release.key, artifact_path=facts.artifact_path, managed=False, _unannounced=True
        ).get()
        if artifact is None:
            return
        if artifact.signature_path is None:
            artifact.signature_path = facts.signature_path
        if artifact.checksum_path is None:
            artifact.checksum_path = facts.checksum_path
        # The hash and key are of the signature the check read, so they only go on a row that names it
        if artifact.signature_path != facts.signature_path:
            return
        if artifact.signature_sha3_256 is None:
            artifact.signature_sha3_256 = facts.signature_sha3_256
        if (artifact.key_fingerprint is None) and (facts.key_fingerprint is not None):
            # The key is only recorded where ATR models it, which every key it verifies with should be
            via = sql.validate_instrumented_attribute
            modelled = await self.__data.execute(
                sqlmodel.select(via(sql.SigningKey.fingerprint)).where(
                    via(sql.SigningKey.fingerprint) == facts.key_fingerprint
                )
            )
            if modelled.scalar_one_or_none() is not None:
                artifact.key_fingerprint = facts.key_fingerprint


def _validate_ignore_patterns(*patterns: str | None) -> None:
    for pattern in patterns:
        if pattern is None:
            continue
        validation.validate_ignore_pattern(pattern)
