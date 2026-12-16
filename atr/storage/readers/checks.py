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

import collections
from typing import TYPE_CHECKING, Final

import atr.attestable as attestable
import atr.db as db
import atr.db.interaction as interaction
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage as storage
import atr.storage.datatypes as datatypes
import atr.util as util

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable, Sequence

MEMBER_STATUSES: Final[tuple[sql.CheckResultStatus, ...]] = (
    sql.CheckResultStatus.BLOCKER,
    sql.CheckResultStatus.CONCERN,
    sql.CheckResultStatus.EXCEPTION,
    sql.CheckResultStatus.SUGGESTION,
)


class GeneralPublic:
    def __init__(
        self,
        read: storage.Read,
        read_as: storage.ReadAsGeneralPublic,
        data: db.Session,
        asf_uid: str | None = None,
    ):
        self.__read = read
        self.__read_as = read_as
        self.__data = data
        self.__asf_uid = read.authorisation.asf_uid

    async def by_release_path(
        self,
        release: sql.Release,
        rel_path: pathlib.Path,
        offset: int,
        limit: int,
        revision: safe.RevisionNumber | None = None,
    ) -> datatypes.CheckResults:
        if revision is None:
            revision = release.safe_latest_revision_number

        path = str(rel_path)
        primary_checks = await interaction.checks_for(
            release, revision, rel_path=path, member=False, caller_data=self.__data
        )
        member_checks = await interaction.checks_for(
            release, revision, rel_path=path, member=True, statuses=MEMBER_STATUSES, caller_data=self.__data
        )
        member_note_count = await interaction.member_note_count(release, path, revision, caller_data=self.__data)

        # Filter out any results that are ignored
        unignored_checks = []
        ignored_checks = []
        match_ignore = await self.ignores_matcher(release.safe_project_key)
        for cr in primary_checks + member_checks:
            if not match_ignore(cr):
                unignored_checks.append(cr)
            else:
                ignored_checks.append(cr)

        # Filter to separate the primary and member results
        primary_results_list = []
        member_results: list[sql.CheckResult] = []
        for result in unignored_checks:
            if result.member_rel_path is None:
                primary_results_list.append(result)
            else:
                member_results.append(result)

        # Order primary results by checker name
        primary_results_list.sort(key=lambda r: r.checker)

        # Order member results by relative path and then by checker name
        member_results.sort(key=lambda r: (r.member_rel_path or "", r.checker))
        member_results_list: dict[str, list[sql.CheckResult]] = {}
        for result in member_results[offset : (offset + limit)]:
            member_results_list.setdefault(result.member_rel_path or "", []).append(result)
        return datatypes.CheckResults(
            primary_results_list,
            member_results_list,
            ignored_checks,
            len(member_results),
            collections.Counter(result.status for result in member_results),
            member_note_count,
        )

    async def dist_results(self, release: sql.Release) -> list[sql.CheckResult]:
        """The results of checking the files on dist of a release ATR didn't publish, after ignores."""
        results = await self.__data.check_result(release_key=release.key, revision_number=None).all()
        match_ignore = await self.ignores_matcher(release.safe_project_key)
        shown = [result for result in results if not match_ignore(result)]
        return sorted(shown, key=lambda result: (result.primary_rel_path or "", result.checker))

    async def ignores(self, project_key: safe.ProjectKey) -> list[sql.CheckResultIgnore]:
        results = await self.__data.check_result_ignore(
            project_key=str(project_key),
        ).all()
        return list(results)

    async def ignores_matcher(
        self,
        project_key: safe.ProjectKey,
    ) -> Callable[[sql.CheckResult], bool]:
        ignores = await self.__data.check_result_ignore(
            project_key=str(project_key),
        ).all()

        def match(cr: sql.CheckResult) -> bool:
            for ignore in ignores:
                if self.__check_ignore_match(cr, ignore):
                    # log.info(f"Ignoring check result {cr} due to ignore {ignore}")
                    return True
            return False

        return match

    async def published_totals(self, releases: Sequence[sql.Release]) -> dict[str, datatypes.PublishedChecks]:
        """Count each release's check results by status, keyed by release key.

        Covers the files of the last checked revision, after the project's ignores, and for a
        release ATR didn't publish the check of its files on dist. A release with neither is
        left out.
        """
        totals: dict[str, datatypes.PublishedChecks] = {}
        matchers: dict[str, Callable[[sql.CheckResult], bool]] = {}
        unrevised: list[sql.Release] = []
        for release in releases:
            project_key = release.safe_project_key
            revision = await attestable.latest_checked_revision_number(project_key, release.safe_version_key)
            attested = (
                await attestable.load(project_key, release.safe_version_key, revision)
                if (revision is not None)
                else None
            )
            if (revision is None) or (attested is None):
                unrevised.append(release)
                continue
            if str(project_key) not in matchers:
                matchers[str(project_key)] = await self.ignores_matcher(project_key)
            counts = await self.__published_total(
                release, revision, set(attestable.path_hashes(attested)), matchers[str(project_key)]
            )
            totals[release.key] = datatypes.PublishedChecks(counts)
        for release in unrevised:
            if (dist_checks := await self.__dist_total(release, matchers)) is not None:
                totals[release.key] = dist_checks
        return totals

    def __check_ignore_match(self, cr: sql.CheckResult, cri: sql.CheckResultIgnore) -> bool:
        # Does not check that the project name matches
        if cr.status == sql.CheckResultStatus.NOTE:
            # Notes are never ignored
            return False
        if cr.status == sql.CheckResultStatus.BLOCKER:
            # Blockers are never ignored
            return False
        if cri.release_glob is not None:
            if not self.__check_ignore_match_pattern(cri.release_glob, str(cr.release_key)):
                return False
        if cri.revision_number is not None:
            if cri.revision_number != cr.revision_number:
                return False
        if cri.checker_glob is not None:
            if not self.__check_ignore_match_pattern(cri.checker_glob, cr.checker):
                return False
        return self.__check_ignore_match_2(cr, cri)

    def __check_ignore_match_2(self, cr: sql.CheckResult, cri: sql.CheckResultIgnore) -> bool:
        if cri.primary_rel_path_glob is not None:
            if not self.__check_ignore_match_pattern(cri.primary_rel_path_glob, cr.primary_rel_path):
                return False
        if cri.member_rel_path_glob is not None:
            if not self.__check_ignore_match_pattern(cri.member_rel_path_glob, cr.member_rel_path):
                return False
        if cri.status is not None:
            if cr.status.value != cri.status.value:
                return False
        if cri.message_glob is not None:
            if not self.__check_ignore_match_pattern(cri.message_glob, cr.message):
                return False
        return True

    def __check_ignore_match_pattern(self, pattern: str | None, value: str | None) -> bool:
        return util.match_ignore_pattern(pattern, value)

    async def __dist_total(
        self, release: sql.Release, matchers: dict[str, Callable[[sql.CheckResult], bool]]
    ) -> datatypes.PublishedChecks | None:
        results = await self.__data.check_result(release_key=release.key, revision_number=None).all()
        if not results:
            return None
        project_key = release.safe_project_key
        if str(project_key) not in matchers:
            matchers[str(project_key)] = await self.ignores_matcher(project_key)
        match_ignore = matchers[str(project_key)]
        counts = collections.Counter(result.status for result in results if not match_ignore(result))
        return datatypes.PublishedChecks(counts, checked=max(result.created for result in results))

    async def __published_total(
        self,
        release: sql.Release,
        revision: safe.RevisionNumber,
        paths: set[str],
        match_ignore: Callable[[sql.CheckResult], bool],
    ) -> collections.Counter[sql.CheckResultStatus]:
        tally = await interaction.checks_tally_for(
            release, revision, statuses=sql.CHECK_RESULT_IGNORABLE_STATUSES, caller_data=self.__data
        )
        total: collections.Counter[sql.CheckResultStatus] = collections.Counter()
        # Notes and blockers can't be ignored, so their grouped counts stand as they are
        for count in tally.counts:
            if (count.primary_rel_path in paths) and (count.status not in sql.CHECK_RESULT_IGNORABLE_STATUSES):
                total[count.status] += count.total
        # Anything else has to be put to the ignores one result at a time
        for result in tally.results:
            if (result.primary_rel_path in paths) and (not match_ignore(result)):
                total[result.status] += 1
        return total
