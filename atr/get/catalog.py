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

import dataclasses
import datetime
from collections.abc import Sequence
from typing import Literal

import atr.api as api
import atr.blueprints.get as get
import atr.db as db
import atr.db.interaction as interaction
import atr.errors as errors
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.validation as validation
import atr.shared.catalog as catalog
import atr.storage as storage
import atr.template as template
import atr.util as util
import atr.web as web


@dataclasses.dataclass
class CatalogQuery(web.PageQuery):
    limit: int = 200
    status: str = "all"


@get.typed
async def project(
    session: web.Public, _catalog: Literal["catalog"], project_key: safe.ProjectKey, query_args: CatalogQuery
) -> str:
    """
    URL: /catalog/<project_key>
    The release catalogue for a project: versions and their artifacts.
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise errors.ASFQuartException(str(e), errorcode=400)
    if query_args.status not in ("all", "released", "archived"):
        raise errors.ASFQuartException("Status must be all, released, or archived", errorcode=400)
    is_archived = None if (query_args.status == "all") else (query_args.status == "archived")
    async with db.session() as data:
        project_obj = await data.project(key=str(project_key)).demand(
            errors.ASFQuartException(f"Project {project_key} not found", errorcode=404)
        )
        project_cycles = await data.project_cycle(project_key=project_obj.key).all()
        rows = await interaction.catalog_version_rows(data, project_obj.key, is_archived=is_archived)
        window = catalog.artifact_window(project_obj.version_method, rows, query_args.offset, query_args.limit)
        artifacts = await _page_artifacts(data, project_obj.key, window)
        ballots = await interaction.published_ballots(data, catalog.voted_releases(artifacts))
    async with storage.read_as_general_public(session) as ragp:
        check_totals = await ragp.checks.published_totals(catalog.checked_releases(artifacts))

    now = datetime.datetime.now(datetime.UTC)
    assembled = catalog.assemble(
        project_obj.version_method, artifacts, project_cycles, now, check_totals=check_totals, ballots=ballots
    )
    versions = catalog.clip_versions(assembled.versions, window, query_args.limit)
    shown = sum(len(entry.artifacts) for entry in versions)
    page = web.page_nav(query_args.offset, query_args.limit, window.count, shown)
    groups = catalog.cycle_groups(versions, project_cycles, now, order=window.versions) if assembled.grouped else []

    return await template.render(
        "catalog.html",
        project=project_obj,
        committee=project_obj.committee,
        versions=versions,
        groups=groups,
        grouped=assembled.grouped,
        api=api,
        format_datetime=util.format_datetime,
        count=window.count,
        limit=query_args.limit,
        page=page,
        status=query_args.status,
        continued_version=window.versions[0] if window.skip else None,
    )


@get.typed
async def vote(
    _session: web.Public,
    _catalog: Literal["catalog"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    _vote: Literal["vote"],
) -> str:
    """
    URL: /catalog/<project_key>/<version_key>/vote
    The ballots of the streamlined vote a published release passed.
    """
    not_found = errors.ASFQuartException(f"No vote record for {project_key} {version_key}", errorcode=404)
    async with db.session() as data:
        release = await data.release(
            project_key=str(project_key), version=str(version_key), phase=sql.ReleasePhase.RELEASE, _project=True
        ).demand(not_found)
        ballots = await interaction.published_ballots(data, [release])
        record = catalog.vote_record(release, ballots.get(release.key))
    if record is None:
        raise not_found
    return await template.render(
        "catalog_vote.html",
        project=release.project,
        version_key=version_key,
        vote=record,
        thread_url=release.vote_thread_url,
    )


async def _page_artifacts(data: db.Session, project_key: str, window: catalog.ArtifactWindow) -> Sequence[sql.Artifact]:
    if not window.versions:
        return []
    return await data.artifact(project_key=project_key, version_in=window.versions, _release=True).all()
