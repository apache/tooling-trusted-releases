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

import contextlib
import functools
import os
from typing import TYPE_CHECKING, Any, Concatenate, Final, TypeGuard, TypeVar

import alembic.command as command
import alembic.config as alembic_config
import sqlalchemy
import sqlalchemy.dialects.sqlite
import sqlalchemy.event as event
import sqlalchemy.ext.asyncio
import sqlalchemy.orm as orm
import sqlalchemy.orm.attributes as attributes
import sqlalchemy.sql
import sqlmodel
import sqlmodel.sql.expression as expression

import atr.config as config
import atr.log as log
import atr.models.schema as schema
import atr.models.sql as sql
import atr.util as util

if TYPE_CHECKING:
    import datetime
    from collections.abc import Awaitable, Callable, Iterator, Sequence

    import asfquart.base as base
    from sqlalchemy.engine.interfaces import DBAPIConnection
    from sqlalchemy.pool.base import ConnectionPoolEntry

global_log_query: bool = False
_global_atr_engine: sqlalchemy.ext.asyncio.AsyncEngine | None = None
_global_atr_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker | None = None
_global_detached_guard_installed: bool = False


T = TypeVar("T")
R = TypeVar("R")


class NotSet:
    """
    A marker class to indicate that a value is not set and thus should
    not be considered. This is different to None.
    """

    _instance = None

    def __new__(cls) -> NotSet:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return log.python_repr(self.__class__.__name__)

    def __copy__(self) -> NotSet:
        return NotSet()

    def __deepcopy__(self, memo: dict[int, Any]) -> NotSet:
        return NotSet()


NOT_SET: Final[NotSet] = NotSet()
type Opt[T] = T | NotSet


class DetachedMutationError(RuntimeError):
    pass


class UnflushedChangesError(RuntimeError):
    pass


class Query[T]:
    def __init__(self, session: Session, query: expression.SelectOfScalar[T]):
        self.query = query
        self.session = session

    def order_by(self, *args: Any, **kwargs: Any) -> Query[T]:
        self.query = self.query.order_by(*args, **kwargs)
        return self

    def where(self, *args: Any, **kwargs: Any) -> Query[T]:
        self.query = self.query.where(*args, **kwargs)
        return self

    def limit(self, count: int) -> Query[T]:
        self.query = self.query.limit(count)
        return self

    def offset(self, count: int) -> Query[T]:
        self.query = self.query.offset(count)
        return self

    def log_query(self, method_name: str, log_query: bool) -> None:
        if not (self.session.log_queries or global_log_query or log_query):
            return
        try:
            compiled_query = self.query.compile(self.session.bind, compile_kwargs={"literal_binds": True})
            log.info(f"Executing query ({method_name}): {compiled_query}")
        except Exception as e:
            log.error(f"Error compiling query for logging ({method_name}): {e}")

    async def get(self, log_query: bool = False) -> T | None:
        self.log_query("get", log_query)
        result = await self.session.execute(self.query)
        return result.unique().scalar_one_or_none()

    async def demand(self, error: Exception, log_query: bool = False) -> T:
        self.log_query("demand", log_query)
        result = await self.session.execute(self.query)
        item = result.unique().scalar_one_or_none()
        if item is None:
            raise error
        return item

    async def all(self, log_query: bool = False) -> Sequence[T]:
        self.log_query("all", log_query)
        result = await self.session.execute(self.query)
        return result.scalars().all()

    async def bulk_upsert(self, items: list[schema.Strict], log_query: bool = False) -> None:
        if not items:
            return

        self.log_query("bulk_upsert", log_query)
        model_class = self.query.column_descriptions[0]["type"]
        stmt = sqlalchemy.dialects.sqlite.insert(model_class).values([item.model_dump() for item in items])
        # TODO: The primary key might not be the index element
        # For example, we might have a unique constraint on other columns
        primary_keys = [key.key for key in sqlalchemy.inspect(model_class).primary_key]
        update_cols = {
            col.key: getattr(stmt.excluded, col.key)
            for col in sqlalchemy.inspect(model_class).c
            if col.key not in primary_keys
        }
        stmt = stmt.on_conflict_do_update(index_elements=primary_keys, set_=update_cols)
        await self.session.execute(stmt)

    # async def execute(self) -> sqlalchemy.Result[tuple[T]]:
    #     return await self.session.execute(self.query)


class Session(sqlalchemy.ext.asyncio.AsyncSession):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        explicit_value_passed_by_sessionmaker = kwargs.pop("log_queries", None)
        super().__init__(*args, **kwargs)

        self.log_queries: bool = global_log_query
        if explicit_value_passed_by_sessionmaker is not None:
            self.log_queries = explicit_value_passed_by_sessionmaker

    # This is __aexit__ and not close() because the async close runs in a shielded task
    # which cannot see an exception that is propagating out of the block
    async def __aexit__(self, type_: Any, value: Any, traceback: Any) -> None:
        sync = self.sync_session
        pending = [o for o in sync.dirty if sync.is_modified(o)] + list(sync.new) + list(sync.deleted)
        await super().__aexit__(type_, value, traceback)
        if pending and (type_ is None):
            names = ", ".join(sorted({type(o).__name__ for o in pending}))
            raise UnflushedChangesError(f"Session closed with uncommitted changes to: {names}")

    # TODO: Need to type all of these arguments correctly

    async def begin_immediate(self) -> None:
        await self.execute(sqlalchemy.text("BEGIN IMMEDIATE"))

    def approval_request(
        self,
        id: Opt[int] = NOT_SET,
        project_key: Opt[str | None] = NOT_SET,
        committee_key: Opt[str] = NOT_SET,
        action: Opt[sql.ApprovalAction] = NOT_SET,
        cap_question_id: Opt[int | None] = NOT_SET,
        status: Opt[sql.ApprovalStatus] = NOT_SET,
        status_in: Opt[Sequence[sql.ApprovalStatus]] = NOT_SET,
        project_key_in: Opt[Sequence[str]] = NOT_SET,
    ) -> Query[sql.ApprovalRequest]:
        query = sqlmodel.select(sql.ApprovalRequest)

        via = sql.validate_instrumented_attribute

        if is_defined(id):
            query = query.where(sql.ApprovalRequest.id == id)
        if is_defined(project_key):
            query = query.where(sql.ApprovalRequest.project_key == project_key)
        if is_defined(committee_key):
            query = query.where(sql.ApprovalRequest.committee_key == committee_key)
        if is_defined(action):
            query = query.where(sql.ApprovalRequest.action == action)
        if is_defined(cap_question_id):
            query = query.where(sql.ApprovalRequest.cap_question_id == cap_question_id)
        if is_defined(status):
            query = query.where(sql.ApprovalRequest.status == status)
        if is_defined(status_in):
            query = query.where(via(sql.ApprovalRequest.status).in_(status_in))
        if is_defined(project_key_in):
            query = query.where(via(sql.ApprovalRequest.project_key).in_(project_key_in))

        return Query(self, query)

    def artifact(
        self,
        project_key: Opt[str] = NOT_SET,
        version: Opt[str] = NOT_SET,
        version_in: Opt[Sequence[str]] = NOT_SET,
        artifact_path: Opt[str] = NOT_SET,
        release_key: Opt[str | None] = NOT_SET,
        key_fingerprint: Opt[str | None] = NOT_SET,
        signature_path: Opt[str | None] = NOT_SET,
        signature_sha3_256: Opt[str | None] = NOT_SET,
        checksum_path: Opt[str | None] = NOT_SET,
        classification: Opt[str | None] = NOT_SET,
        svn_revision: Opt[int | None] = NOT_SET,
        svn_committer: Opt[str | None] = NOT_SET,
        download_path_suffix: Opt[str | None] = NOT_SET,
        managed: Opt[bool] = NOT_SET,
        _release: bool = False,
        _unannounced: bool = False,
    ) -> Query[sql.Artifact]:
        query = sqlmodel.select(sql.Artifact)
        via = sql.validate_instrumented_attribute

        # ATR records its artifacts when it publishes them, ahead of the announce, and those
        # rows are not part of the catalogue until then. Only a caller that wants the record of
        # what's in SVN, whatever the release's phase, asks for them
        if not _unannounced:
            query = query.where(catalogued_artifact())

        if is_defined(project_key):
            query = query.where(sql.Artifact.project_key == project_key)
        if is_defined(version):
            query = query.where(sql.Artifact.version == version)
        if is_defined(version_in):
            query = query.where(via(sql.Artifact.version).in_(version_in))
        if is_defined(artifact_path):
            query = query.where(sql.Artifact.artifact_path == artifact_path)
        if is_defined(release_key):
            query = query.where(sql.Artifact.release_key == release_key)
        if is_defined(key_fingerprint):
            query = query.where(sql.Artifact.key_fingerprint == key_fingerprint)
        if is_defined(signature_path):
            query = query.where(sql.Artifact.signature_path == signature_path)
        if is_defined(signature_sha3_256):
            query = query.where(sql.Artifact.signature_sha3_256 == signature_sha3_256)
        if is_defined(checksum_path):
            query = query.where(sql.Artifact.checksum_path == checksum_path)
        if is_defined(classification):
            query = query.where(sql.Artifact.classification == classification)
        if is_defined(svn_revision):
            query = query.where(sql.Artifact.svn_revision == svn_revision)
        if is_defined(svn_committer):
            query = query.where(sql.Artifact.svn_committer == svn_committer)
        if is_defined(download_path_suffix):
            query = query.where(sql.Artifact.download_path_suffix == download_path_suffix)
        if is_defined(managed):
            query = query.where(sql.Artifact.managed == managed)

        if _release:
            query = query.options(joined_load(sql.Artifact.release))

        return Query(self, query)

    def banner(
        self,
        id: Opt[int] = NOT_SET,
    ) -> Query[sql.Banner]:
        query = sqlmodel.select(sql.Banner)

        if is_defined(id):
            query = query.where(sql.Banner.id == id)

        return Query(self, query)

    def check_result(
        self,
        id: Opt[int] = NOT_SET,
        id_in: Opt[list[int]] = NOT_SET,
        release_key: Opt[str] = NOT_SET,
        revision_number: Opt[str | None] = NOT_SET,
        checker: Opt[str] = NOT_SET,
        primary_rel_path: Opt[str | None] = NOT_SET,
        member_rel_path: Opt[str | None] = NOT_SET,
        created: Opt[datetime.datetime] = NOT_SET,
        status: Opt[sql.CheckResultStatus] = NOT_SET,
        message: Opt[str] = NOT_SET,
        data: Opt[Any] = NOT_SET,
        inputs_hash: Opt[str] = NOT_SET,
        inputs_hash_in: Opt[list[str]] = NOT_SET,
        _release: bool = False,
    ) -> Query[sql.CheckResult]:
        query = sqlmodel.select(sql.CheckResult)

        via = sql.validate_instrumented_attribute

        if is_defined(id):
            query = query.where(sql.CheckResult.id == id)
        if is_defined(id_in):
            query = query.where(via(sql.CheckResult.id).in_(id_in))
        if is_defined(release_key):
            query = query.where(sql.CheckResult.release_key == release_key)
        if is_defined(revision_number):
            query = query.where(sql.CheckResult.revision_number == revision_number)
        if is_defined(checker):
            query = query.where(sql.CheckResult.checker == checker)
        if is_defined(primary_rel_path):
            query = query.where(sql.CheckResult.primary_rel_path == primary_rel_path)
        if is_defined(member_rel_path):
            query = query.where(sql.CheckResult.member_rel_path == member_rel_path)
        if is_defined(created):
            query = query.where(sql.CheckResult.created == created)
        if is_defined(status):
            query = query.where(sql.CheckResult.status == status)
        if is_defined(message):
            query = query.where(sql.CheckResult.message == message)
        if is_defined(data):
            query = query.where(sql.CheckResult.data == data)
        if is_defined(inputs_hash):
            query = query.where(sql.CheckResult.inputs_hash == inputs_hash)
        if is_defined(inputs_hash_in):
            query = query.where(via(sql.CheckResult.inputs_hash).in_(inputs_hash_in))

        if _release:
            query = query.options(joined_load(sql.CheckResult.release))

        return Query(self, query)

    def check_result_ignore(
        self,
        project_key: Opt[str] = NOT_SET,
        release_glob: Opt[str] = NOT_SET,
        revision_number: Opt[str] = NOT_SET,
        checker_glob: Opt[str] = NOT_SET,
        primary_rel_path_glob: Opt[str] = NOT_SET,
        member_rel_path_glob: Opt[str] = NOT_SET,
        status: Opt[sql.CheckResultStatusIgnore] = NOT_SET,
        message_glob: Opt[str] = NOT_SET,
    ) -> Query[sql.CheckResultIgnore]:
        query = sqlmodel.select(sql.CheckResultIgnore)

        if is_defined(project_key):
            query = query.where(sql.CheckResultIgnore.project_key == project_key)
        if is_defined(release_glob):
            query = query.where(sql.CheckResultIgnore.release_glob == release_glob)
        if is_defined(revision_number):
            query = query.where(sql.CheckResultIgnore.revision_number == revision_number)
        if is_defined(checker_glob):
            query = query.where(sql.CheckResultIgnore.checker_glob == checker_glob)
        if is_defined(primary_rel_path_glob):
            query = query.where(sql.CheckResultIgnore.primary_rel_path_glob == primary_rel_path_glob)
        if is_defined(member_rel_path_glob):
            query = query.where(sql.CheckResultIgnore.member_rel_path_glob == member_rel_path_glob)
        if is_defined(status):
            query = query.where(sql.CheckResultIgnore.status == status)
        if is_defined(message_glob):
            query = query.where(sql.CheckResultIgnore.message_glob == message_glob)

        return Query(self, query)

    def client_login(
        self,
        code_hash: Opt[str] = NOT_SET,
        asf_uid: Opt[str] = NOT_SET,
        challenge: Opt[str] = NOT_SET,
        created: Opt[int] = NOT_SET,
        expires: Opt[int] = NOT_SET,
    ) -> Query[sql.ClientLogin]:
        query = sqlmodel.select(sql.ClientLogin)

        if is_defined(code_hash):
            query = query.where(sql.ClientLogin.code_hash == code_hash)
        if is_defined(asf_uid):
            query = query.where(sql.ClientLogin.asf_uid == asf_uid)
        if is_defined(challenge):
            query = query.where(sql.ClientLogin.challenge == challenge)
        if is_defined(created):
            query = query.where(sql.ClientLogin.created == created)
        if is_defined(expires):
            query = query.where(sql.ClientLogin.expires == expires)

        return Query(self, query)

    def committee(
        self,
        key: Opt[str] = NOT_SET,
        name: Opt[str] = NOT_SET,
        charter: Opt[str | None] = NOT_SET,
        is_podling: Opt[bool] = NOT_SET,
        is_archived: Opt[bool] = NOT_SET,
        archived: Opt[datetime.datetime | None] = NOT_SET,
        keys_mode: Opt[sql.KeysMode] = NOT_SET,
        vote_mode: Opt[sql.VoteMode | None] = NOT_SET,
        automatic_vote_resolution: Opt[bool | None] = NOT_SET,
        mail_addresses: Opt[list[str]] = NOT_SET,
        catalog_reviewed: Opt[bool] = NOT_SET,
        github_oidc_enabled: Opt[bool] = NOT_SET,
        mail_domain: Opt[str | None] = NOT_SET,
        parent_committee_key: Opt[str] = NOT_SET,
        updated: Opt[datetime.datetime | None] = NOT_SET,
        updated_by: Opt[str | None] = NOT_SET,
        update_type: Opt[sql.UpdateType] = NOT_SET,
        committee_members: Opt[list[str]] = NOT_SET,
        committers: Opt[list[str]] = NOT_SET,
        release_managers: Opt[list[str]] = NOT_SET,
        name_in: Opt[list[str]] = NOT_SET,
        has_member: Opt[str] = NOT_SET,
        has_committer: Opt[str] = NOT_SET,
        has_participant: Opt[str] = NOT_SET,
        _child_committees: bool = False,
        _projects: bool = False,
        _signing_certificates: bool = False,
        _signing_keys: bool = False,
    ) -> Query[sql.Committee]:
        via = sql.validate_instrumented_attribute
        query = sqlmodel.select(sql.Committee)

        if is_defined(key):
            query = query.where(sql.Committee.key == key)
        if is_defined(name):
            query = query.where(sql.Committee.name == name)
        if is_defined(charter):
            query = query.where(sql.Committee.charter == charter)
        if is_defined(is_podling):
            query = query.where(sql.Committee.is_podling == is_podling)
        if is_defined(is_archived):
            query = query.where(sql.Committee.is_archived == is_archived)
        if is_defined(archived):
            query = query.where(sql.Committee.archived == archived)
        if is_defined(keys_mode):
            query = query.where(sql.Committee.keys_mode == keys_mode)
        if is_defined(vote_mode):
            query = query.where(sql.Committee.vote_mode == vote_mode)
        if is_defined(automatic_vote_resolution):
            query = query.where(sql.Committee.automatic_vote_resolution == automatic_vote_resolution)
        if is_defined(mail_addresses):
            query = query.where(sql.Committee.mail_addresses == mail_addresses)
        if is_defined(catalog_reviewed):
            query = query.where(sql.Committee.catalog_reviewed == catalog_reviewed)
        if is_defined(github_oidc_enabled):
            query = query.where(sql.Committee.github_oidc_enabled == github_oidc_enabled)
        if is_defined(mail_domain):
            query = query.where(sql.Committee.mail_domain == mail_domain)
        if is_defined(parent_committee_key):
            query = query.where(sql.Committee.parent_committee_key == parent_committee_key)
        if is_defined(updated):
            query = query.where(sql.Committee.updated == updated)
        if is_defined(updated_by):
            query = query.where(sql.Committee.updated_by == updated_by)
        if is_defined(update_type):
            query = query.where(sql.Committee.update_type == update_type)
        if is_defined(committee_members):
            query = query.where(sql.Committee.committee_members == committee_members)
        if is_defined(committers):
            query = query.where(sql.Committee.committers == committers)
        if is_defined(release_managers):
            query = query.where(sql.Committee.release_managers == release_managers)

        if is_defined(name_in):
            query = query.where(via(sql.Committee.key).in_(name_in))
        if is_defined(has_member):
            query = query.where(via(sql.Committee.committee_members).contains(has_member))
        if is_defined(has_committer):
            query = query.where(via(sql.Committee.committers).contains(has_committer))
        if is_defined(has_participant):
            query = query.where(
                via(sql.Committee.committee_members).contains(has_participant)
                | via(sql.Committee.committers).contains(has_participant)
            )

        if _child_committees:
            query = query.options(select_in_load(sql.Committee.child_committees))
        if _projects:
            query = query.options(select_in_load(sql.Committee.projects))
        if _signing_certificates and _signing_keys:
            query = query.options(
                select_in_load_nested(sql.Committee.signing_certificates, sql.SigningCertificate.signing_keys)
            )
        elif _signing_certificates:
            query = query.options(select_in_load(sql.Committee.signing_certificates))

        return Query(self, query)

    def cycle_overrides(
        self,
        project_key: Opt[str] = NOT_SET,
        cycle: Opt[str] = NOT_SET,
        settings: Opt[dict[str, Any]] = NOT_SET,
        updated: Opt[datetime.datetime | None] = NOT_SET,
        updated_by: Opt[str | None] = NOT_SET,
        update_type: Opt[sql.UpdateType] = NOT_SET,
    ) -> Query[sql.CycleOverrides]:
        query = sqlmodel.select(sql.CycleOverrides)

        if is_defined(project_key):
            query = query.where(sql.CycleOverrides.project_key == project_key)
        if is_defined(cycle):
            query = query.where(sql.CycleOverrides.cycle == cycle)
        if is_defined(settings):
            query = query.where(sql.CycleOverrides.settings == settings)
        if is_defined(updated):
            query = query.where(sql.CycleOverrides.updated == updated)
        if is_defined(updated_by):
            query = query.where(sql.CycleOverrides.updated_by == updated_by)
        if is_defined(update_type):
            query = query.where(sql.CycleOverrides.update_type == update_type)

        return Query(self, query)

    def dist_held_release(
        self,
        id: Opt[int] = NOT_SET,
        area: Opt[str] = NOT_SET,
        committee_key: Opt[str | None] = NOT_SET,
        subproject: Opt[str | None] = NOT_SET,
        version: Opt[str] = NOT_SET,
        released: Opt[datetime.datetime] = NOT_SET,
        archived: Opt[datetime.datetime | None] = NOT_SET,
        created: Opt[datetime.datetime] = NOT_SET,
    ) -> Query[sql.DistHeldRelease]:
        # files and commits are JSON, so they have no filter
        query = sqlmodel.select(sql.DistHeldRelease)

        if is_defined(id):
            query = query.where(sql.DistHeldRelease.id == id)
        if is_defined(area):
            query = query.where(sql.DistHeldRelease.area == area)
        if is_defined(committee_key):
            query = query.where(sql.DistHeldRelease.committee_key == committee_key)
        if is_defined(subproject):
            query = query.where(sql.DistHeldRelease.subproject == subproject)
        if is_defined(version):
            query = query.where(sql.DistHeldRelease.version == version)
        if is_defined(released):
            query = query.where(sql.DistHeldRelease.released == released)
        if is_defined(archived):
            query = query.where(sql.DistHeldRelease.archived == archived)
        if is_defined(created):
            query = query.where(sql.DistHeldRelease.created == created)

        return Query(self, query)

    def dist_rule(
        self,
        id: Opt[int] = NOT_SET,
        kind: Opt[sql.DistRuleKind] = NOT_SET,
        committee: Opt[str | None] = NOT_SET,
        subproject: Opt[str | None] = NOT_SET,
        pattern: Opt[str | None] = NOT_SET,
        target: Opt[str | None] = NOT_SET,
        enabled: Opt[bool] = NOT_SET,
        note: Opt[str | None] = NOT_SET,
    ) -> Query[sql.DistRule]:
        query = sqlmodel.select(sql.DistRule)

        if is_defined(id):
            query = query.where(sql.DistRule.id == id)
        if is_defined(kind):
            query = query.where(sql.DistRule.kind == kind)
        if is_defined(committee):
            query = query.where(sql.DistRule.committee == committee)
        if is_defined(subproject):
            query = query.where(sql.DistRule.subproject == subproject)
        if is_defined(pattern):
            query = query.where(sql.DistRule.pattern == pattern)
        if is_defined(target):
            query = query.where(sql.DistRule.target == target)
        if is_defined(enabled):
            query = query.where(sql.DistRule.enabled == enabled)
        if is_defined(note):
            query = query.where(sql.DistRule.note == note)

        return Query(self, query)

    def distribution(
        self,
        release_key: Opt[str] = NOT_SET,
        platform: Opt[sql.DistributionPlatform] = NOT_SET,
        owner_namespace: Opt[str] = NOT_SET,
        package: Opt[str] = NOT_SET,
        version: Opt[str] = NOT_SET,
        status: Opt[sql.DistributionStatus] = NOT_SET,
        staging: Opt[bool] = NOT_SET,
        staging_repository: Opt[str | None] = NOT_SET,
        checksum: Opt[str | None] = NOT_SET,
        project_key: Opt[str] = NOT_SET,
        _with_release: bool = False,
        _with_release_project: bool = False,
        _limit: Opt[int] = NOT_SET,
    ) -> Query[sql.Distribution]:
        query = sqlmodel.select(sql.Distribution)
        if is_defined(release_key):
            query = query.where(sql.Distribution.release_key == release_key)
        if is_defined(project_key):
            via = sql.validate_instrumented_attribute
            project_releases = sqlmodel.select(sql.Release.key).where(sql.Release.project_key == project_key)
            query = query.where(via(sql.Distribution.release_key).in_(project_releases))
        if is_defined(platform):
            query = query.where(sql.Distribution.platform == platform)
        if is_defined(owner_namespace):
            query = query.where(sql.Distribution.owner_namespace == owner_namespace)
        if is_defined(package):
            query = query.where(sql.Distribution.package == package)
        if is_defined(version):
            query = query.where(sql.Distribution.version == version)
        if is_defined(status):
            query = query.where(sql.Distribution.status == status)
        if is_defined(staging):
            query = query.where(sql.Distribution.staging == staging)
        if is_defined(staging_repository):
            query = query.where(sql.Distribution.staging_repository == staging_repository)
        if is_defined(checksum):
            query = query.where(sql.Distribution.checksum == checksum)
        if _with_release_project:
            query = query.options(joined_load_nested(sql.Distribution.release, sql.Release.project))
        elif _with_release:
            query = query.options(joined_load(sql.Distribution.release))
        if is_defined(_limit):
            query = query.limit(_limit)
        return Query(self, query)

    def expected_distribution(
        self,
        project_key: Opt[str] = NOT_SET,
        platform: Opt[sql.DistributionPlatform] = NOT_SET,
        owner_namespace: Opt[str] = NOT_SET,
        package: Opt[str] = NOT_SET,
        version_pattern: Opt[str] = NOT_SET,
    ) -> Query[sql.ExpectedDistribution]:
        query = sqlmodel.select(sql.ExpectedDistribution)
        if is_defined(project_key):
            query = query.where(sql.ExpectedDistribution.project_key == project_key)
        if is_defined(platform):
            query = query.where(sql.ExpectedDistribution.platform == platform)
        if is_defined(owner_namespace):
            query = query.where(sql.ExpectedDistribution.owner_namespace == owner_namespace)
        if is_defined(package):
            query = query.where(sql.ExpectedDistribution.package == package)
        if is_defined(version_pattern):
            query = query.where(sql.ExpectedDistribution.version_pattern == version_pattern)
        return Query(self, query)

    async def execute_query(self, query: sqlalchemy.sql.expression.Executable) -> sqlalchemy.engine.Result:
        if (self.log_queries or global_log_query) and isinstance(query, sqlalchemy.sql.expression.Select):
            try:
                dialect = self.bind.dialect if self.bind else sqlalchemy.dialects.sqlite.dialect()
                compiled_query = query.compile(dialect=dialect, compile_kwargs={"literal_binds": True})
                log.info(f"Executing query (execute_query): {compiled_query}")
            except Exception as e:
                log.error(f"Error compiling query for logging: {e}")
        execution_result: sqlalchemy.engine.Result = await self.execute(query)
        return execution_result

    def gate_config(
        self,
        id: Opt[int] = NOT_SET,
        repository_id: Opt[int] = NOT_SET,
        repository: Opt[str] = NOT_SET,
        committee_key: Opt[str] = NOT_SET,
        environment: Opt[str] = NOT_SET,
        workflow: Opt[str] = NOT_SET,
        event: Opt[str] = NOT_SET,
        ref_type: Opt[str] = NOT_SET,
        ref_pattern: Opt[str] = NOT_SET,
        notify: Opt[str] = NOT_SET,
        previous_id: Opt[int | None] = NOT_SET,
        status: Opt[sql.GateStatus] = NOT_SET,
        decisions: Opt[dict[str, bool]] = NOT_SET,
        decided: Opt[datetime.datetime | None] = NOT_SET,
    ) -> Query[sql.GateConfig]:
        query = sqlmodel.select(sql.GateConfig)

        if is_defined(id):
            query = query.where(sql.GateConfig.id == id)
        if is_defined(repository_id):
            query = query.where(sql.GateConfig.repository_id == repository_id)
        if is_defined(repository):
            query = query.where(sql.GateConfig.repository == repository)
        if is_defined(committee_key):
            query = query.where(sql.GateConfig.committee_key == committee_key)
        if is_defined(environment):
            query = query.where(sql.GateConfig.environment == environment)
        if is_defined(workflow):
            query = query.where(sql.GateConfig.workflow == workflow)
        if is_defined(event):
            query = query.where(sql.GateConfig.event == event)
        if is_defined(ref_type):
            query = query.where(sql.GateConfig.ref_type == ref_type)
        if is_defined(ref_pattern):
            query = query.where(sql.GateConfig.ref_pattern == ref_pattern)
        if is_defined(notify):
            query = query.where(sql.GateConfig.notify == notify)
        if is_defined(previous_id):
            query = query.where(sql.GateConfig.previous_id == previous_id)
        if is_defined(status):
            query = query.where(sql.GateConfig.status == status)
        if is_defined(decisions):
            query = query.where(sql.GateConfig.decisions == decisions)
        if is_defined(decided):
            query = query.where(sql.GateConfig.decided == decided)

        return Query(self, query)

    def gate_request(
        self,
        id: Opt[int] = NOT_SET,
        repository_id: Opt[int] = NOT_SET,
        run_id: Opt[int | None] = NOT_SET,
        run_attempt: Opt[int | None] = NOT_SET,
        head_sha: Opt[str] = NOT_SET,
        ref: Opt[str] = NOT_SET,
        actor: Opt[str] = NOT_SET,
        actor_asf_uid: Opt[str | None] = NOT_SET,
        status: Opt[sql.GateStatus] = NOT_SET,
        decisions: Opt[dict[str, bool]] = NOT_SET,
        decided: Opt[datetime.datetime | None] = NOT_SET,
    ) -> Query[sql.GateRequest]:
        query = sqlmodel.select(sql.GateRequest)

        if is_defined(id):
            query = query.where(sql.GateRequest.id == id)
        if is_defined(repository_id):
            query = query.where(sql.GateRequest.repository_id == repository_id)
        if is_defined(run_id):
            query = query.where(sql.GateRequest.run_id == run_id)
        if is_defined(run_attempt):
            query = query.where(sql.GateRequest.run_attempt == run_attempt)
        if is_defined(head_sha):
            query = query.where(sql.GateRequest.head_sha == head_sha)
        if is_defined(ref):
            query = query.where(sql.GateRequest.ref == ref)
        if is_defined(actor):
            query = query.where(sql.GateRequest.actor == actor)
        if is_defined(actor_asf_uid):
            query = query.where(sql.GateRequest.actor_asf_uid == actor_asf_uid)
        if is_defined(status):
            query = query.where(sql.GateRequest.status == status)
        if is_defined(decisions):
            query = query.where(sql.GateRequest.decisions == decisions)
        if is_defined(decided):
            query = query.where(sql.GateRequest.decided == decided)

        return Query(self, query)

    async def ns_text_del(self, ns: str, key: str, commit: bool = True) -> None:
        stmt = sqlalchemy.delete(sql.TextValue).where(
            sql.validate_instrumented_attribute(sql.TextValue.ns) == ns,
            sql.validate_instrumented_attribute(sql.TextValue.key) == key,
        )
        await self.execute(stmt)
        if commit is True:
            await self.commit()

    async def ns_text_del_all(self, ns: str, commit: bool = True) -> None:
        stmt = sqlalchemy.delete(sql.TextValue).where(
            sql.validate_instrumented_attribute(sql.TextValue.ns) == ns,
        )
        await self.execute(stmt)
        if commit is True:
            await self.commit()

    async def ns_text_get(self, ns: str, key: str) -> str | None:
        stmt = sqlalchemy.select(sql.TextValue).where(
            sql.validate_instrumented_attribute(sql.TextValue.ns) == ns,
            sql.validate_instrumented_attribute(sql.TextValue.key) == key,
        )
        result = await self.execute(stmt)
        match result.scalar_one_or_none():
            case sql.TextValue(value=value):
                return value
            case None:
                return None

    async def ns_text_set(self, ns: str, key: str, value: str, commit: bool = True) -> None:
        # Don't use sql.insert(), it won't give on_conflict_do_update()
        stmt = sqlalchemy.dialects.sqlite.insert(sql.TextValue).values((ns, key, value))
        stmt = stmt.on_conflict_do_update(index_elements=[sql.TextValue.ns, sql.TextValue.key], set_=dict(value=value))
        await self.execute(stmt)
        if commit is True:
            await self.commit()

    def key_attestable(
        self,
        fingerprint: Opt[str] = NOT_SET,
        seq: Opt[int] = NOT_SET,
        operation: Opt[sql.KeyOperation] = NOT_SET,
        source: Opt[str] = NOT_SET,
        input: Opt[bytes | None] = NOT_SET,
        deletions: Opt[bytes | None] = NOT_SET,
        additions: Opt[bytes | None] = NOT_SET,
        updated: Opt[datetime.datetime] = NOT_SET,
        actor: Opt[str] = NOT_SET,
        role: Opt[sql.KeyRole] = NOT_SET,
    ) -> Query[sql.KeyAttestable]:
        query = sqlmodel.select(sql.KeyAttestable)

        if is_defined(fingerprint):
            query = query.where(sql.KeyAttestable.fingerprint == fingerprint)
        if is_defined(seq):
            query = query.where(sql.KeyAttestable.seq == seq)
        if is_defined(operation):
            query = query.where(sql.KeyAttestable.operation == operation)
        if is_defined(source):
            query = query.where(sql.KeyAttestable.source == source)
        if is_defined(input):
            query = query.where(sql.KeyAttestable.input == input)
        if is_defined(deletions):
            query = query.where(sql.KeyAttestable.deletions == deletions)
        if is_defined(additions):
            query = query.where(sql.KeyAttestable.additions == additions)
        if is_defined(updated):
            query = query.where(sql.KeyAttestable.updated == updated)
        if is_defined(actor):
            query = query.where(sql.KeyAttestable.actor == actor)
        if is_defined(role):
            query = query.where(sql.KeyAttestable.role == role)

        return Query(self, query)

    def mailing_list(
        self,
        domain: Opt[str] = NOT_SET,
        label: Opt[str] = NOT_SET,
    ) -> Query[sql.MailingList]:
        query = sqlmodel.select(sql.MailingList)

        if is_defined(domain):
            query = query.where(sql.MailingList.domain == domain)
        if is_defined(label):
            query = query.where(sql.MailingList.label == label)

        return Query(self, query)

    def personal_access_token(
        self,
        token_hash: Opt[str] = NOT_SET,
        id: Opt[int] = NOT_SET,
        asfuid: Opt[str] = NOT_SET,
        created_by: Opt[str] = NOT_SET,
        is_system: Opt[bool] = False,
        created: Opt[datetime.datetime] = NOT_SET,
        expires: Opt[datetime.datetime] = NOT_SET,
        last_used: Opt[datetime.datetime | None] = NOT_SET,
        expiry_reminder_days: Opt[int | None] = NOT_SET,
        label: Opt[str | None] = NOT_SET,
        allowed_ip: Opt[str | None] = NOT_SET,
    ) -> Query[sql.PersonalAccessToken]:
        # is_system defaults to False; pass NOT_SET to span both kinds.
        query = sqlmodel.select(sql.PersonalAccessToken)
        if is_defined(token_hash):
            query = query.where(sql.PersonalAccessToken.token_hash == token_hash)
        if is_defined(id):
            query = query.where(sql.PersonalAccessToken.id == id)
        if is_defined(asfuid):
            query = query.where(sql.PersonalAccessToken.asfuid == asfuid)
        if is_defined(created_by):
            query = query.where(sql.PersonalAccessToken.created_by == created_by)
        if is_defined(is_system):
            query = query.where(sql.PersonalAccessToken.is_system == is_system)
        if is_defined(created):
            query = query.where(sql.PersonalAccessToken.created == created)
        if is_defined(expires):
            query = query.where(sql.PersonalAccessToken.expires == expires)
        if is_defined(last_used):
            query = query.where(sql.PersonalAccessToken.last_used == last_used)
        if is_defined(expiry_reminder_days):
            query = query.where(sql.PersonalAccessToken.expiry_reminder_days == expiry_reminder_days)
        if is_defined(label):
            query = query.where(sql.PersonalAccessToken.label == label)
        if is_defined(allowed_ip):
            query = query.where(sql.PersonalAccessToken.allowed_ip == allowed_ip)
        return Query(self, query)

    def project(
        self,
        key: Opt[str] = NOT_SET,
        name: Opt[str] = NOT_SET,
        committee_key: Opt[str] = NOT_SET,
        committee_key_in: Opt[Sequence[str]] = NOT_SET,
        release_policy_id: Opt[int] = NOT_SET,
        status: Opt[sql.ProjectStatus] = NOT_SET,
        _committee: bool = True,
        _releases: bool = False,
        _distribution_channels: bool = False,
        _super_project: bool = False,
        _release_policy: bool = False,
        _committee_signing_certificates: bool = False,
    ) -> Query[sql.Project]:
        query = sqlmodel.select(sql.Project)

        if is_defined(key):
            query = query.where(sql.Project.key == key)
        if is_defined(name):
            query = query.where(sql.Project.name == name)
        if is_defined(committee_key):
            query = query.where(sql.Project.committee_key == committee_key)
        if is_defined(committee_key_in):
            query = query.where(sql.validate_instrumented_attribute(sql.Project.committee_key).in_(committee_key_in))
        if is_defined(release_policy_id):
            query = query.where(sql.Project.release_policy_id == release_policy_id)
        if is_defined(status):
            query = query.where(sql.Project.status == status)

        # Avoid multiple loaders for Project.committee on the same path
        if _committee_signing_certificates:
            query = query.options(
                joined_load(sql.Project.committee).selectinload(
                    sql.validate_instrumented_attribute(sql.Committee.signing_certificates)
                )
            )
        elif _committee:
            query = query.options(joined_load(sql.Project.committee))

        if _releases:
            query = query.options(select_in_load(sql.Project.releases_including_embargoed))
        if _super_project:
            query = query.options(joined_load(sql.Project.super_project))
        if _release_policy:
            query = query.options(joined_load(sql.Project.release_policy))

        return Query(self, query)

    def project_cycle(
        self,
        cycle_key: Opt[str] = NOT_SET,
        project_key: Opt[str] = NOT_SET,
        cycle: Opt[str] = NOT_SET,
        _project: bool = False,
        _releases: bool = False,
    ) -> Query[sql.ProjectCycle]:
        query = sqlmodel.select(sql.ProjectCycle)

        if is_defined(cycle_key):
            query = query.where(sql.ProjectCycle.cycle_key == cycle_key)
        if is_defined(project_key):
            query = query.where(sql.ProjectCycle.project_key == project_key)
        if is_defined(cycle):
            query = query.where(sql.ProjectCycle.cycle == cycle)

        if _project:
            query = query.options(joined_load(sql.ProjectCycle.project))
        if _releases:
            query = query.options(select_in_load(sql.ProjectCycle.releases))

        return Query(self, query)

    def project_security_options(
        self,
        project_key: Opt[str] = NOT_SET,
        github_upload_workflow_paths: Opt[list[str]] = NOT_SET,
        github_upload_ref_type: Opt[str] = NOT_SET,
        github_upload_ref_patterns: Opt[list[str]] = NOT_SET,
        keyserver_upload: Opt[bool] = NOT_SET,
        github_upload_workflow_paths_has: Opt[str] = NOT_SET,
    ) -> Query[sql.ProjectSecurityOptions]:
        query = sqlmodel.select(sql.ProjectSecurityOptions)
        via = sql.validate_instrumented_attribute

        if is_defined(project_key):
            query = query.where(sql.ProjectSecurityOptions.project_key == project_key)
        if is_defined(github_upload_workflow_paths):
            query = query.where(sql.ProjectSecurityOptions.github_upload_workflow_paths == github_upload_workflow_paths)
        if is_defined(github_upload_ref_type):
            query = query.where(sql.ProjectSecurityOptions.github_upload_ref_type == github_upload_ref_type)
        if is_defined(github_upload_ref_patterns):
            query = query.where(sql.ProjectSecurityOptions.github_upload_ref_patterns == github_upload_ref_patterns)
        if is_defined(keyserver_upload):
            query = query.where(sql.ProjectSecurityOptions.keyserver_upload == keyserver_upload)

        if is_defined(github_upload_workflow_paths_has):
            query = query.where(
                via(sql.ProjectSecurityOptions.github_upload_workflow_paths).contains(github_upload_workflow_paths_has)
            )

        return Query(self, query)

    def pub_sub_failure(
        self,
        id: Opt[int] = NOT_SET,
        cursor: Opt[str | None] = NOT_SET,
    ) -> Query[sql.PubSubFailure]:
        query = sqlmodel.select(sql.PubSubFailure)

        if is_defined(id):
            query = query.where(sql.PubSubFailure.id == id)
        if is_defined(cursor):
            query = query.where(sql.PubSubFailure.cursor == cursor)

        return Query(self, query)

    def signing_certificate(
        self,
        fingerprint: Opt[str] = NOT_SET,
        primary_declared_uid: Opt[str | None] = NOT_SET,
        secondary_declared_uids: Opt[list[str]] = NOT_SET,
        apache_uid: Opt[str | None] = NOT_SET,
        ascii_armored_key: Opt[str] = NOT_SET,
        deleted: Opt[bool] = False,
        historic_use: Opt[bool] = NOT_SET,
        _committees: bool = False,
        _signing_keys: bool = False,
    ) -> Query[sql.SigningCertificate]:
        via = sql.validate_instrumented_attribute
        query = sqlmodel.select(sql.SigningCertificate)

        if is_defined(fingerprint):
            query = query.where(via(sql.SigningCertificate.fingerprint) == fingerprint)
        if is_defined(primary_declared_uid):
            query = query.where(via(sql.SigningCertificate.primary_declared_uid) == primary_declared_uid)
        if is_defined(secondary_declared_uids):
            query = query.where(via(sql.SigningCertificate.secondary_declared_uids) == secondary_declared_uids)
        if is_defined(apache_uid):
            query = query.where(via(sql.SigningCertificate.apache_uid) == apache_uid)
        if is_defined(ascii_armored_key):
            query = query.where(via(sql.SigningCertificate.ascii_armored_key) == ascii_armored_key)
        if is_defined(deleted):
            if deleted:
                query = query.where(via(sql.SigningCertificate.deleted).is_not(None))
            else:
                query = query.where(via(sql.SigningCertificate.deleted).is_(None))
        if is_defined(historic_use):
            query = query.where(via(sql.SigningCertificate.historic_use) == historic_use)

        if _committees:
            query = query.options(select_in_load(sql.SigningCertificate.committees))
        if _signing_keys:
            query = query.options(select_in_load(sql.SigningCertificate.signing_keys))

        return Query(self, query)

    async def query_all(self, stmt: sqlalchemy.Select[Any]) -> list[Any]:
        result = await self.execute(stmt)
        return list(result.scalars().all())

    async def query_first(self, stmt: sqlalchemy.Select[Any]) -> Any | None:
        result = await self.execute(stmt)
        return result.scalars().first()

    async def query_one(self, stmt: sqlalchemy.Select[Any]) -> Any:
        result = await self.execute(stmt)
        return result.scalars().one()

    async def query_one_or_none(self, stmt: sqlalchemy.Select[Any]) -> Any | None:
        result = await self.execute(stmt)
        return result.scalars().one_or_none()

    def quarantined(
        self,
        id: Opt[int] = NOT_SET,
        release_key: Opt[str] = NOT_SET,
        status: Opt[sql.QuarantineStatus] = NOT_SET,
        status_in: Opt[Sequence[sql.QuarantineStatus]] = NOT_SET,
        token: Opt[str] = NOT_SET,
        _release: bool = False,
    ) -> Query[sql.Quarantined]:
        query = sqlmodel.select(sql.Quarantined)

        via = sql.validate_instrumented_attribute
        if is_defined(id):
            query = query.where(via(sql.Quarantined.id) == id)
        if is_defined(release_key):
            query = query.where(sql.Quarantined.release_key == release_key)
        if is_defined(status):
            query = query.where(sql.Quarantined.status == status)
        if is_defined(status_in):
            query = query.where(via(sql.Quarantined.status).in_(status_in))
        if is_defined(token):
            query = query.where(sql.Quarantined.token == token)

        if _release:
            query = query.options(joined_load(sql.Quarantined.release))

        return Query(self, query)

    def release(
        self,
        key: Opt[str] = NOT_SET,
        phase: Opt[sql.ReleasePhase] = NOT_SET,
        created: Opt[datetime.datetime] = NOT_SET,
        project_key: Opt[str] = NOT_SET,
        package_managers: Opt[list[str]] = NOT_SET,
        version: Opt[str] = NOT_SET,
        sboms: Opt[list[str]] = NOT_SET,
        release_policy_id: Opt[int] = NOT_SET,
        latest_revision_number: Opt[str | None] = NOT_SET,
        voted_revision_number: Opt[str | None] = NOT_SET,
        _project: bool = True,
        _committee: bool = True,
        _release_policy: bool = False,
        _project_release_policy: bool = False,
        _revisions: bool = False,
        _distributions: bool = False,
        _cycle: bool = False,
    ) -> Query[sql.Release]:
        query = sqlmodel.select(sql.Release)

        if is_defined(key):
            query = query.where(sql.Release.key == key)
        if is_defined(phase):
            query = query.where(sql.Release.phase == phase)
        if is_defined(created):
            query = query.where(sql.Release.created == created)
        if is_defined(project_key):
            query = query.where(sql.Release.project_key == project_key)
        if is_defined(package_managers):
            query = query.where(sql.Release.package_managers == package_managers)
        if is_defined(version):
            query = query.where(sql.Release.version == version)
        if is_defined(sboms):
            query = query.where(sql.Release.sboms == sboms)
        if is_defined(release_policy_id):
            query = query.where(sql.Release.release_policy_id == release_policy_id)
        if is_defined(voted_revision_number):
            query = query.where(sql.Release.voted_revision_number == voted_revision_number)
        if is_defined(latest_revision_number):
            # Must define the subquery explicitly, mirroring the column_property
            # In other words, this doesn't work:
            # query = query.where(models.Release.latest_revision_number == latest_revision_number)
            query = query.where(sql.latest_revision_number_query() == latest_revision_number)

        # Avoid multiple loaders for Release.project on the same path
        if _committee:
            query = query.options(joined_load_nested(sql.Release.project, sql.Project.committee))
        elif _project:
            query = query.options(joined_load(sql.Release.project))

        if _release_policy:
            query = query.options(joined_load(sql.Release.release_policy))
        if _project_release_policy:
            query = query.options(joined_load_nested(sql.Release.project, sql.Project.release_policy))
        if _revisions:
            query = query.options(select_in_load(sql.Release.revisions))
        if _distributions:
            query = query.options(joined_load(sql.Release.distributions))
        if _cycle:
            query = query.options(joined_load(sql.Release.cycle))

        return Query(self, query)

    async def release_file_classification_at(
        self,
        release_key: str,
        path: str,
        at_revision_seq: int,
    ) -> str | None:
        via = sql.validate_instrumented_attribute
        query = (
            sqlmodel.select(sql.ReleaseFileState)
            .where(
                sql.ReleaseFileState.release_key == release_key,
                sql.ReleaseFileState.path == path,
                via(sql.ReleaseFileState.since_revision_seq) <= at_revision_seq,
            )
            .order_by(via(sql.ReleaseFileState.since_revision_seq).desc())
            .limit(1)
        )
        result = await self.execute(query)
        row = result.scalar_one_or_none()
        if (row is None) or (not row.present):
            return None
        return row.classification

    async def release_file_classifications_at(
        self,
        release_key: str,
        at_revision_seq: int,
    ) -> dict[str, str]:
        via = sql.validate_instrumented_attribute
        query = (
            sqlmodel.select(sql.ReleaseFileState)
            .where(
                sql.ReleaseFileState.release_key == release_key,
                via(sql.ReleaseFileState.since_revision_seq) <= at_revision_seq,
            )
            .order_by(
                sql.ReleaseFileState.path,
                via(sql.ReleaseFileState.since_revision_seq).desc(),
            )
        )
        result = await self.execute(query)
        rows = result.scalars().all()
        classifications: dict[str, str] = {}
        seen: set[str] = set()
        for row in rows:
            if row.path in seen:
                continue
            seen.add(row.path)
            if row.present and (row.classification is not None):
                classifications[row.path] = row.classification
        return classifications

    async def release_file_hash_at(
        self,
        release_key: str,
        path: str,
        at_revision_seq: int,
    ) -> str | None:
        via = sql.validate_instrumented_attribute
        query = (
            sqlmodel.select(sql.ReleaseFileState)
            .where(
                sql.ReleaseFileState.release_key == release_key,
                sql.ReleaseFileState.path == path,
                via(sql.ReleaseFileState.since_revision_seq) <= at_revision_seq,
            )
            .order_by(via(sql.ReleaseFileState.since_revision_seq).desc())
            .limit(1)
        )
        result = await self.execute(query)
        row = result.scalar_one_or_none()
        if (row is None) or (not row.present):
            return None
        return row.content_hash

    async def release_file_hashes_at(
        self,
        release_key: str,
        at_revision_seq: int,
    ) -> dict[str, str]:
        via = sql.validate_instrumented_attribute
        query = (
            sqlmodel.select(sql.ReleaseFileState)
            .where(
                sql.ReleaseFileState.release_key == release_key,
                via(sql.ReleaseFileState.since_revision_seq) <= at_revision_seq,
            )
            .order_by(
                sql.ReleaseFileState.path,
                via(sql.ReleaseFileState.since_revision_seq).desc(),
            )
        )
        result = await self.execute(query)
        rows = result.scalars().all()
        hashes: dict[str, str] = {}
        seen: set[str] = set()
        for row in rows:
            if row.path in seen:
                continue
            seen.add(row.path)
            if row.present and (row.content_hash is not None):
                hashes[row.path] = row.content_hash
        return hashes

    def release_file_state(
        self,
        release_key: Opt[str] = NOT_SET,
        path: Opt[str] = NOT_SET,
        since_revision_seq: Opt[int] = NOT_SET,
        present: Opt[bool] = NOT_SET,
        content_hash: Opt[str | None] = NOT_SET,
        classification: Opt[str | None] = NOT_SET,
    ) -> Query[sql.ReleaseFileState]:
        query = sqlmodel.select(sql.ReleaseFileState)

        if is_defined(release_key):
            query = query.where(sql.ReleaseFileState.release_key == release_key)
        if is_defined(path):
            query = query.where(sql.ReleaseFileState.path == path)
        if is_defined(since_revision_seq):
            query = query.where(sql.ReleaseFileState.since_revision_seq == since_revision_seq)
        if is_defined(present):
            query = query.where(sql.ReleaseFileState.present == present)
        if is_defined(content_hash):
            query = query.where(sql.ReleaseFileState.content_hash == content_hash)
        if is_defined(classification):
            query = query.where(sql.ReleaseFileState.classification == classification)

        return Query(self, query)

    def release_policy(
        self,
        id: Opt[int] = NOT_SET,
        min_hours: Opt[int] = NOT_SET,
        release_checklist: Opt[str] = NOT_SET,
        github_repository_name: Opt[str] = NOT_SET,
        github_vote_workflow_path: Opt[list[str]] = NOT_SET,
        github_finish_workflow_path: Opt[list[str]] = NOT_SET,
        github_vote_workflow_path_has: Opt[str] = NOT_SET,
        github_finish_workflow_path_has: Opt[str] = NOT_SET,
        _project: bool = False,
    ) -> Query[sql.ReleasePolicy]:
        query = sqlmodel.select(sql.ReleasePolicy)
        via = sql.validate_instrumented_attribute

        if is_defined(id):
            query = query.where(sql.ReleasePolicy.id == id)
        if is_defined(min_hours):
            query = query.where(sql.ReleasePolicy.min_hours == min_hours)
        if is_defined(release_checklist):
            query = query.where(sql.ReleasePolicy.release_checklist == release_checklist)
        if is_defined(github_repository_name):
            query = query.where(sql.ReleasePolicy.github_repository_name == github_repository_name)
        if is_defined(github_vote_workflow_path):
            query = query.where(sql.ReleasePolicy.github_vote_workflow_path == github_vote_workflow_path)
        if is_defined(github_vote_workflow_path_has):
            query = query.where(
                via(sql.ReleasePolicy.github_vote_workflow_path).contains(github_vote_workflow_path_has)
            )
        if is_defined(github_finish_workflow_path):
            query = query.where(sql.ReleasePolicy.github_finish_workflow_path == github_finish_workflow_path)
        if is_defined(github_finish_workflow_path_has):
            query = query.where(
                via(sql.ReleasePolicy.github_finish_workflow_path).contains(github_finish_workflow_path_has)
            )

        if _project:
            query = query.options(joined_load(sql.ReleasePolicy.project))

        return Query(self, query)

    def revision(
        self,
        key: Opt[str] = NOT_SET,
        release_key: Opt[str] = NOT_SET,
        seq: Opt[int] = NOT_SET,
        number: Opt[str] = NOT_SET,
        asfuid: Opt[str] = NOT_SET,
        created: Opt[datetime.datetime] = NOT_SET,
        phase: Opt[sql.ReleasePhase] = NOT_SET,
        parent_key: Opt[str | None] = NOT_SET,
        description: Opt[str | None] = NOT_SET,
        _release: bool = False,
        _parent: bool = False,
        _child: bool = False,
    ) -> Query[sql.Revision]:
        query = sqlmodel.select(sql.Revision)

        if is_defined(key):
            query = query.where(sql.Revision.key == key)
        if is_defined(release_key):
            query = query.where(sql.Revision.release_key == release_key)
        if is_defined(seq):
            query = query.where(sql.Revision.seq == seq)
        if is_defined(number):
            query = query.where(sql.Revision.number == number)
        if is_defined(asfuid):
            query = query.where(sql.Revision.asfuid == asfuid)
        if is_defined(created):
            query = query.where(sql.Revision.created == created)
        if is_defined(phase):
            query = query.where(sql.Revision.phase == phase)
        if is_defined(parent_key):
            query = query.where(sql.Revision.parent_key == parent_key)
        if is_defined(description):
            query = query.where(sql.Revision.description == description)

        if _release:
            query = query.options(joined_load(sql.Revision.release))
        if _parent:
            query = query.options(joined_load(sql.Revision.parent))
        if _child:
            query = query.options(joined_load(sql.Revision.child))

        return Query(self, query)

    def revision_counter(
        self,
        release_key: Opt[str] = NOT_SET,
        last_allocated_number: Opt[int] = NOT_SET,
    ) -> Query[sql.RevisionCounter]:
        query = sqlmodel.select(sql.RevisionCounter)

        if is_defined(release_key):
            query = query.where(sql.RevisionCounter.release_key == release_key)
        if is_defined(last_allocated_number):
            query = query.where(sql.RevisionCounter.last_allocated_number == last_allocated_number)

        return Query(self, query)

    def signature_hint(
        self,
        hint: Opt[str] = NOT_SET,
        hint_in: Opt[Sequence[str]] = NOT_SET,
    ) -> Query[sql.SignatureHint]:
        query = sqlmodel.select(sql.SignatureHint)

        if is_defined(hint):
            query = query.where(sql.SignatureHint.hint == hint)
        if is_defined(hint_in):
            query = query.where(sql.validate_instrumented_attribute(sql.SignatureHint.hint).in_(hint_in))

        return Query(self, query)

    def ssh_key(
        self,
        fingerprint: Opt[str] = NOT_SET,
        key: Opt[str] = NOT_SET,
        asf_uid: Opt[str] = NOT_SET,
    ) -> Query[sql.SSHKey]:
        query = sqlmodel.select(sql.SSHKey)

        if is_defined(fingerprint):
            query = query.where(sql.SSHKey.fingerprint == fingerprint)
        if is_defined(key):
            query = query.where(sql.SSHKey.key == key)
        if is_defined(asf_uid):
            query = query.where(sql.SSHKey.asf_uid == asf_uid)

        return Query(self, query)

    def task(
        self,
        id: Opt[int] = NOT_SET,
        status: Opt[sql.TaskStatus] = NOT_SET,
        status_in: Opt[list[sql.TaskStatus]] = NOT_SET,
        task_type: Opt[str] = NOT_SET,
        task_args: Opt[Any] = NOT_SET,
        inputs_hash: Opt[str] = NOT_SET,
        asf_uid: Opt[str] = NOT_SET,
        added: Opt[datetime.datetime] = NOT_SET,
        started: Opt[datetime.datetime | None] = NOT_SET,
        pid: Opt[int | None] = NOT_SET,
        pid_created: Opt[float | None] = NOT_SET,
        completed: Opt[datetime.datetime | None] = NOT_SET,
        result: Opt[Any | None] = NOT_SET,
        error: Opt[str | None] = NOT_SET,
        project_key: Opt[str | None] = NOT_SET,
        version_key: Opt[str | None] = NOT_SET,
        revision_number: Opt[str | None] = NOT_SET,
        primary_rel_path: Opt[str | None] = NOT_SET,
        _workflow: bool = False,
    ) -> Query[sql.Task]:
        query = sqlmodel.select(sql.Task)

        via = sql.validate_instrumented_attribute
        if is_defined(id):
            query = query.where(sql.Task.id == id)
        if is_defined(status):
            query = query.where(sql.Task.status == status)
        if is_defined(status_in):
            query = query.where(via(sql.Task.status).in_(status_in))
        if is_defined(task_type):
            query = query.where(sql.Task.task_type == task_type)
        if is_defined(task_args):
            query = query.where(sql.Task.task_args == task_args)
        if is_defined(inputs_hash):
            query = query.where(sql.Task.inputs_hash == inputs_hash)
        if is_defined(asf_uid):
            query = query.where(sql.Task.asf_uid == asf_uid)
        if is_defined(added):
            query = query.where(sql.Task.added == added)
        if is_defined(started):
            query = query.where(sql.Task.started == started)
        if is_defined(pid):
            query = query.where(sql.Task.pid == pid)
        if is_defined(pid_created):
            query = query.where(sql.Task.pid_created == pid_created)
        if is_defined(completed):
            query = query.where(sql.Task.completed == completed)
        if is_defined(result):
            query = query.where(sql.Task.result == result)
        if is_defined(error):
            query = query.where(sql.Task.error == error)
        if is_defined(project_key):
            query = query.where(sql.Task.project_key == project_key)
        if is_defined(version_key):
            query = query.where(sql.Task.version_key == version_key)
        if is_defined(revision_number):
            query = query.where(sql.Task.revision_number == revision_number)
        if is_defined(primary_rel_path):
            query = query.where(sql.Task.primary_rel_path == primary_rel_path)

        if _workflow:
            query = query.options(joined_load(sql.Task.workflow))

        return Query(self, query)

    def text_value(
        self,
        ns: Opt[str] = NOT_SET,
        key: Opt[str] = NOT_SET,
        value: Opt[str] = NOT_SET,
    ) -> Query[sql.TextValue]:
        query = sqlmodel.select(sql.TextValue)

        if is_defined(ns):
            query = query.where(sql.TextValue.ns == ns)
        if is_defined(key):
            query = query.where(sql.TextValue.key == key)
        if is_defined(value):
            query = query.where(sql.TextValue.value == value)

        return Query(self, query)

    def user(self, asf_uid: Opt[str] = NOT_SET) -> Query[sql.User]:
        query = sqlmodel.select(sql.User)

        if is_defined(asf_uid):
            query = query.where(sql.User.asfuid == asf_uid)

        return Query(self, query)

    def usersession(self, uid: Opt[str] = NOT_SET) -> Query[sql.UserSession]:
        query = sqlmodel.select(sql.UserSession)

        if is_defined(uid):
            query = query.where(sql.UserSession.uid == uid)

        return Query(self, query)

    def vote_identification(
        self,
        release_key: Opt[str] = NOT_SET,
        asf_eid: Opt[str] = NOT_SET,
        voter_asf_uid: Opt[str] = NOT_SET,
        asf_uid: Opt[str] = NOT_SET,
        created: Opt[datetime.datetime] = NOT_SET,
    ) -> Query[sql.VoteIdentification]:
        query = sqlmodel.select(sql.VoteIdentification)

        if is_defined(release_key):
            query = query.where(sql.VoteIdentification.release_key == release_key)
        if is_defined(asf_eid):
            query = query.where(sql.VoteIdentification.asf_eid == asf_eid)
        if is_defined(voter_asf_uid):
            query = query.where(sql.VoteIdentification.voter_asf_uid == voter_asf_uid)
        if is_defined(asf_uid):
            query = query.where(sql.VoteIdentification.asf_uid == asf_uid)
        if is_defined(created):
            query = query.where(sql.VoteIdentification.created == created)

        return Query(self, query)

    def vote_interpretation(
        self,
        release_key: Opt[str] = NOT_SET,
        asf_eid: Opt[str] = NOT_SET,
        choice: Opt[sql.VoteChoice] = NOT_SET,
        asf_uid: Opt[str] = NOT_SET,
        created: Opt[datetime.datetime] = NOT_SET,
    ) -> Query[sql.VoteInterpretation]:
        query = sqlmodel.select(sql.VoteInterpretation)

        if is_defined(release_key):
            query = query.where(sql.VoteInterpretation.release_key == release_key)
        if is_defined(asf_eid):
            query = query.where(sql.VoteInterpretation.asf_eid == asf_eid)
        if is_defined(choice):
            query = query.where(sql.VoteInterpretation.choice == choice)
        if is_defined(asf_uid):
            query = query.where(sql.VoteInterpretation.asf_uid == asf_uid)
        if is_defined(created):
            query = query.where(sql.VoteInterpretation.created == created)

        return Query(self, query)

    def workflow_jwt(
        self,
        jti: Opt[str] = NOT_SET,
        project_key: Opt[str] = NOT_SET,
        expires: Opt[int] = NOT_SET,
        asf_uid: Opt[str] = NOT_SET,
        github_uid: Opt[str] = NOT_SET,
        github_nid: Opt[int] = NOT_SET,
    ) -> Query[sql.WorkflowJwt]:
        query = sqlmodel.select(sql.WorkflowJwt)

        if is_defined(jti):
            query = query.where(sql.WorkflowJwt.jti == jti)
        if is_defined(project_key):
            query = query.where(sql.WorkflowJwt.project_key == project_key)
        if is_defined(expires):
            query = query.where(sql.WorkflowJwt.expires == expires)
        if is_defined(asf_uid):
            query = query.where(sql.WorkflowJwt.asf_uid == asf_uid)
        if is_defined(github_uid):
            query = query.where(sql.WorkflowJwt.github_uid == github_uid)
        if is_defined(github_nid):
            query = query.where(sql.WorkflowJwt.github_nid == github_nid)

        return Query(self, query)

    def workflow_ssh_key(
        self,
        fingerprint: Opt[str] = NOT_SET,
        key: Opt[str] = NOT_SET,
        project_key: Opt[str] = NOT_SET,
        expires: Opt[int] = NOT_SET,
        asf_uid: Opt[str] = NOT_SET,
        github_uid: Opt[str] = NOT_SET,
        github_nid: Opt[int] = NOT_SET,
    ) -> Query[sql.WorkflowSSHKey]:
        query = sqlmodel.select(sql.WorkflowSSHKey)

        if is_defined(fingerprint):
            query = query.where(sql.WorkflowSSHKey.fingerprint == fingerprint)
        if is_defined(key):
            query = query.where(sql.WorkflowSSHKey.key == key)
        if is_defined(project_key):
            query = query.where(sql.WorkflowSSHKey.project_key == project_key)
        if is_defined(expires):
            query = query.where(sql.WorkflowSSHKey.expires == expires)
        if is_defined(asf_uid):
            query = query.where(sql.WorkflowSSHKey.asf_uid == asf_uid)
        if is_defined(github_uid):
            query = query.where(sql.WorkflowSSHKey.github_uid == github_uid)
        if is_defined(github_nid):
            query = query.where(sql.WorkflowSSHKey.github_nid == github_nid)

        return Query(self, query)

    def workflow_status(
        self,
        workflow_id: Opt[str] = NOT_SET,
        run_id: Opt[int] = NOT_SET,
        project_key: Opt[str] = NOT_SET,
        task_id: Opt[int] = NOT_SET,
        status: Opt[str] = NOT_SET,
        status_in: Opt[list[str]] = NOT_SET,
    ) -> Query[sql.WorkflowStatus]:
        via = sql.validate_instrumented_attribute
        query = sqlmodel.select(sql.WorkflowStatus)

        if is_defined(workflow_id):
            query = query.where(sql.WorkflowStatus.workflow_id == workflow_id)
        if is_defined(run_id):
            query = query.where(sql.WorkflowStatus.run_id == run_id)
        if is_defined(project_key):
            query = query.where(sql.WorkflowStatus.project_key == project_key)
        if is_defined(task_id):
            query = query.where(sql.WorkflowStatus.task_id == task_id)
        if is_defined(status):
            query = query.where(sql.WorkflowStatus.status == status)
        if is_defined(status_in):
            query = query.where(via(sql.WorkflowStatus.status).in_(status_in))

        return Query(self, query)


def catalogued_artifact() -> sqlalchemy.ColumnElement[bool]:
    """The condition for an artifact row to be in the catalogue.

    Every row is, apart from a managed one whose release ATR has published but not yet announced.
    """
    via = sql.validate_instrumented_attribute
    # Aliased so that a query which already joins the release doesn't correlate this one away
    unannounced = orm.aliased(sql.Release)
    awaiting_announce = (
        sqlalchemy.select(sqlalchemy.literal(1))
        .where(via(unannounced.key) == via(sql.Artifact.release_key))
        .where(via(unannounced.phase) != sql.ReleasePhase.RELEASE)
        .correlate(sql.Artifact)
        .exists()
    )
    return sqlalchemy.or_(via(sql.Artifact.managed).is_(False), ~awaiting_announce)


async def create_async_engine(app_config: type[config.AppConfig]) -> sqlalchemy.ext.asyncio.AsyncEngine:
    absolute_db_path = os.path.join(app_config.STATE_DIR, app_config.SQLITE_DB_PATH)
    # Three slashes are required before either a relative or absolute path
    sqlite_url = f"sqlite+aiosqlite:///{absolute_db_path}"
    # Use aiosqlite for async SQLite access
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        sqlite_url,
        connect_args={
            "check_same_thread": False,
            "timeout": 30,
        },
    )

    # Set SQLite pragmas for better performance
    # Use 64 MB for the cache_size, and 5000ms for busy_timeout
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection: DBAPIConnection, _connection_record: ConnectionPoolEntry) -> None:
        log.info("Setting pragmas for new SQLite connection")
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA cache_size=-64000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA strict=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    # The journal_mode=WAL pragma persists in the database file header
    # We write it once at startup to ensure that it is set
    async with engine.begin() as conn:
        await conn.execute(sqlalchemy.text("PRAGMA journal_mode=WAL"))

    return engine


def ensure_session(caller_data: Session | None) -> Session | contextlib.nullcontext[Session]:
    if caller_data is None:
        return session()
    return contextlib.nullcontext(caller_data)


def init_database(app: base.QuartApp) -> None:
    """
    Creates and initializes the database for a QuartApp.

    The database is created and an AsyncSession is registered as extension for the app.
    Any pending migrations are executed.
    """

    @app.before_serving
    async def create() -> None:
        global _global_atr_engine, _global_atr_sessionmaker

        app_config = config.get()
        engine = await create_async_engine(app_config)
        _global_atr_engine = engine

        _global_atr_sessionmaker = sqlalchemy.ext.asyncio.async_sessionmaker(
            bind=engine, class_=Session, expire_on_commit=False
        )
        install_detached_mutation_guard()

        # Run any pending migrations on startup
        log.info("Applying database migrations via init_database...")
        alembic_ini_path = os.path.join(app_config.PROJECT_ROOT, "alembic.ini")
        alembic_cfg = alembic_config.Config(alembic_ini_path)

        # Construct synchronous URLs
        absolute_db_path = os.path.join(app_config.STATE_DIR, app_config.SQLITE_DB_PATH)
        sync_sqlalchemy_url = f"sqlite:///{absolute_db_path}"
        log.info(f"Setting Alembic URL for command: {sync_sqlalchemy_url}")
        alembic_cfg.set_main_option("sqlalchemy.url", sync_sqlalchemy_url)

        # Ensure that Alembic finds the migrations directory relative to project root
        migrations_dir_path = os.path.join(app_config.PROJECT_ROOT, "migrations")
        log.info(f"Setting Alembic script_location for command: {migrations_dir_path}")
        alembic_cfg.set_main_option("script_location", migrations_dir_path)

        try:
            log.info("Running alembic upgrade head...")
            command.upgrade(alembic_cfg, "head")
            log.info("Database migrations applied successfully")
        except Exception:
            log.exception("Failed to apply database migrations during startup")
            raise

        try:
            log.info("Running alembic check...")
            command.check(alembic_cfg)
            log.info("Alembic check passed: DB schema matches models")
        except Exception:
            log.exception("Failed to check database migrations during startup")
            raise


async def init_database_for_worker() -> None:
    global _global_atr_engine, _global_atr_sessionmaker

    log.info(f"Creating database for worker {os.getpid()}")
    engine = await create_async_engine(config.get())
    _global_atr_engine = engine
    _global_atr_sessionmaker = sqlalchemy.ext.asyncio.async_sessionmaker(
        bind=engine, class_=Session, expire_on_commit=False
    )
    install_detached_mutation_guard()


def install_detached_mutation_guard() -> None:
    global _global_detached_guard_installed
    if _global_detached_guard_installed:
        return
    for mapper in sqlmodel.SQLModel._sa_registry.mappers:
        for prop in mapper.attrs:
            instrumented = getattr(mapper.class_, prop.key)
            if instrumented.impl.collection:
                event.listen(instrumented, "append", _collection_guard(prop.key))
                event.listen(instrumented, "remove", _collection_guard(prop.key))
            else:
                event.listen(instrumented, "set", _scalar_guard(prop.key))
    _global_detached_guard_installed = True


def is_defined[T](v: T | NotSet) -> TypeGuard[T]:
    return not isinstance(v, NotSet)


def is_undefined(v: object | NotSet) -> TypeGuard[NotSet]:
    return isinstance(v, NotSet)


def joined_load(*entities: Any) -> orm.strategy_options._AbstractLoad:
    """Eagerly load the given entities from the query using joinedload."""
    validated_entities = []
    for entity in entities:
        if not isinstance(entity, orm.InstrumentedAttribute):
            raise ValueError(f"Object must be an orm.InstrumentedAttribute, got: {type(entity)}")
        validated_entities.append(entity)
    return orm.joinedload(*validated_entities)


def joined_load_nested(parent: Any, *descendants: Any) -> orm.strategy_options._AbstractLoad:
    """Eagerly load the given nested entities from the query using joinedload."""
    if not isinstance(parent, orm.InstrumentedAttribute):
        raise ValueError(f"Parent must be an orm.InstrumentedAttribute, got: {type(parent)}")
    for descendant in descendants:
        if not isinstance(descendant, orm.InstrumentedAttribute):
            raise ValueError(f"Descendant must be an orm.InstrumentedAttribute, got: {type(descendant)}")
    return orm.joinedload(parent).joinedload(*descendants)


@contextlib.contextmanager
def log_queries() -> Iterator[None]:
    """A context manager to temporarily enable global query logging."""
    global global_log_query
    original_global_log_query_state = global_log_query
    global_log_query = True
    try:
        yield
    finally:
        global_log_query = original_global_log_query_state


def select_in_load(*entities: Any) -> orm.strategy_options._AbstractLoad:
    """Eagerly load the given entities from the query."""
    validated_entities = []
    for entity in entities:
        if not isinstance(entity, orm.InstrumentedAttribute):
            raise ValueError(f"Object must be an orm.InstrumentedAttribute, got: {type(entity)}")
        validated_entities.append(entity)
    return orm.selectinload(*validated_entities)


def select_in_load_nested(parent: Any, *descendants: Any) -> orm.strategy_options._AbstractLoad:
    """Eagerly load the given nested entities from the query."""
    if not isinstance(parent, orm.InstrumentedAttribute):
        raise ValueError(f"Parent must be an orm.InstrumentedAttribute, got: {type(parent)}")
    for descendant in descendants:
        if not isinstance(descendant, orm.InstrumentedAttribute):
            raise ValueError(f"Descendant must be an orm.InstrumentedAttribute, got: {type(descendant)}")
    result = orm.selectinload(parent)
    for descendant in descendants:
        result = result.selectinload(descendant)
    return result


def session(log_queries: bool | None = None) -> Session:
    """Create a new asynchronous database session."""
    # FIXME: occasionally you see this in the console output
    # <sys>:0: SAWarning: The garbage collector is trying to clean up non-checked-in connection <AdaptedConnection
    # <Connection(Thread-291, started daemon 138838634661440)>>, which will be dropped, as it cannot be safely
    # terminated. Please ensure that SQLAlchemy pooled connections are returned to the pool explicitly, either by
    # calling ``close()`` or by using appropriate context managers to manage their lifecycle.

    # Not fully clear where this is coming from, but we could experiment by returning a session like that:
    # async def session() -> AsyncGenerator[Session, None]:
    #     async with _global_atr_sessionmaker() as session:
    #         yield session

    # from FastAPI documentation:
    # https://fastapi-users.github.io/fastapi-users/latest/configuration/databases/sqlalchemy/

    global _global_atr_sessionmaker
    if _global_atr_sessionmaker is None:
        raise RuntimeError("Call db.init_database or db.init_database_for_worker first, before calling db.session")

    if log_queries is not None:
        session_instance = util.validate_as_type(_global_atr_sessionmaker(log_queries=log_queries), Session)
    else:
        session_instance = util.validate_as_type(_global_atr_sessionmaker(), Session)
    return session_instance


def session_commit_function[**P, R](
    func: Callable[Concatenate[Session, P], Awaitable[R]],
) -> Callable[P, Awaitable[R]]:
    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        async with session() as data:
            async with data.begin():
                return await func(data, *args, **kwargs)

    return wrapper


def session_function[**P, R](
    func: Callable[Concatenate[Session, P], Awaitable[R]],
) -> Callable[P, Awaitable[R]]:
    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        async with session() as data:
            return await func(data, *args, **kwargs)

    return wrapper


def set_committed_value(instance: object, key: str, value: object) -> None:
    """Populate an attribute as if loaded, without marking the instance dirty or firing events."""
    attributes.set_committed_value(instance, key, value)


async def shutdown_database() -> None:
    if _global_atr_engine:
        log.info("Closing database")
        await _global_atr_engine.dispose()
    else:
        log.info("No database to close")


def _check_detached(target: object, attr_key: str, initiator: attributes.AttributeEventToken) -> None:
    if not attributes.instance_state(target).detached:
        return
    # Setting a back-populated relationship fires the other side first, so we name
    # the attribute the caller wrote, which the initiator records
    origin = f"{initiator.impl.class_.__name__}.{initiator.impl.key}"
    touched = f"{type(target).__name__}.{attr_key}"
    where = origin if (origin == touched) else f"{origin} (via {touched})"
    raise DetachedMutationError(
        f"{where} was set on a detached instance - its session has closed, so this write would be silently discarded"
    )


def _collection_guard(attr_key: str) -> Callable[[object, object, attributes.AttributeEventToken], None]:
    def guard(target: object, value: object, initiator: attributes.AttributeEventToken) -> None:
        _check_detached(target, attr_key, initiator)

    return guard


def _scalar_guard(attr_key: str) -> Callable[[object, object, object, attributes.AttributeEventToken], None]:
    def guard(target: object, value: object, old_value: object, initiator: attributes.AttributeEventToken) -> None:
        _check_detached(target, attr_key, initiator)

    return guard
