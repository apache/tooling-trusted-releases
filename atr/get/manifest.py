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
from typing import Literal

import atr.api as api
import atr.attestable as attestable
import atr.blueprints.get as get
import atr.db as db
import atr.db.interaction as interaction
import atr.errors as errors
import atr.get.docs as docs
import atr.get.download as download
import atr.htm as htm
import atr.models.attestable as models
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.validation as validation
import atr.render as render
import atr.template as template
import atr.util as util
import atr.web as web


@dataclasses.dataclass
class ManifestQuery(web.PageQuery):
    limit: int = 250


@get.typed
async def selected(
    _session: web.Public,
    _manifest: Literal["manifest"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision_number: safe.RevisionNumber,
    query_args: ManifestQuery,
) -> str:
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise errors.ASFQuartException(str(e), errorcode=400)
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            errors.ASFQuartException(errors.RELEASE_NOT_FOUND, errorcode=404)
        )
    recorded = await attestable.load(project_key, version_key, revision_number)
    if recorded is None:
        raise errors.ASFQuartException(errors.MANIFEST_NOT_FOUND, errorcode=404)
    downloadable = (release.phase != sql.ReleasePhase.RELEASE) and (
        await interaction.release_revision_voted_on(release, revision_number)
    )
    return await template.blank(
        title=f"File manifest for {release.short_display_name}, ATR revision {revision_number}",
        content=_render_page(release, revision_number, recorded, query_args, downloadable=downloadable),
    )


def _page_url(release: sql.Release, revision_number: safe.RevisionNumber, limit: int, offset: int | None) -> str | None:
    if offset is None:
        return None
    return util.as_url(
        selected,
        project_key=release.project_key,
        version_key=release.version,
        revision_number=revision_number,
        limit=limit,
        offset=offset,
    )


def _render_page(
    release: sql.Release,
    revision_number: safe.RevisionNumber,
    recorded: models.Attestable,
    query_args: ManifestQuery,
    *,
    downloadable: bool,
) -> htm.Element:
    path_hashes = attestable.path_hashes(recorded)
    entries = sorted(path_hashes.items())[query_args.offset : (query_args.offset + query_args.limit)]
    pagination = web.page_nav(query_args.offset, query_args.limit, len(path_hashes), len(entries))
    paged = (pagination.previous_offset is not None) or (pagination.next_offset is not None)
    page = htm.Block()
    page.h1["File manifest"]
    page.p[
        "Files recorded for ",
        htm.strong[release.project.display_name],
        " ",
        htm.em[release.version],
        ", ATR revision ",
        htm.code[str(revision_number)],
        ".",
    ]
    page.p[f"{util.plural(len(path_hashes), 'file')} recorded."]
    if downloadable:
        page.p[
            htm.a(
                href=util.as_url(
                    download.revision_empty,
                    project_key=release.project_key,
                    version_key=release.version,
                    revision_number=revision_number,
                )
            )["Download the files in this revision"]
        ]
    if not release.is_embargoed:
        page.p[
            htm.a(
                href=util.as_url(
                    api.release_manifest,
                    project_key=release.project_key,
                    version_key=release.version,
                    revision=revision_number,
                )
            )["JSON manifest"]
        ]
    if not path_hashes:
        page.p(".text-muted")["This revision contains no files."]
        return page.collect()
    page.p[
        "SHA3-256 is a digest of each file's exact bytes, for comparison with a file you have downloaded. ",
        "An archive's SWHID identifies the files inside it, not the archive file itself. ",
        "Neither value is a signature, so verify signatures against the committee KEYS file as usual. ",
        "Not recorded means that ATR did not store that value for this file, and does not indicate a problem. ",
        htm.a(href=util.as_url(docs.page, path="file-manifest"))["What these values mean"],
        ".",
    ]
    missing_sizes = sum(content_hash not in recorded.hashes for content_hash in path_hashes.values())
    if missing_sizes:
        page.div(".alert.alert-warning")[f"Recorded sizes are unavailable for {util.plural(missing_sizes, 'file')}."]
    if paged and entries:
        page.p[f"Showing files {pagination.start} to {pagination.end} of {len(path_hashes)}."]
    if entries:
        _render_table(page, entries, recorded)
    else:
        page.p(".text-muted")["This page contains no files."]
    if paged:
        render.html_page_nav(
            page,
            aria_label="File manifest pages",
            previous_url=_page_url(release, revision_number, query_args.limit, pagination.previous_offset),
            next_url=_page_url(release, revision_number, query_args.limit, pagination.next_offset),
        )
    return page.collect()


def _render_table(page: htm.Block, entries: list[tuple[str, str]], recorded: models.Attestable) -> None:
    with page.block(
        htm.div(".table-responsive.atr-manifest-scroll", tabindex=0, role="region", aria_label="File manifest")
    ) as container:
        with container.block(htm.table, classes=".table.table-striped.atr-manifest-table") as table:
            table.thead[
                htm.tr[
                    htm.th(scope="col")["Path"],
                    htm.th(".text-end", scope="col")["Size (bytes)"],
                    htm.th(scope="col")["SHA3-256"],
                    htm.th(scope="col")["Inner-directory SWHID"],
                ]
            ]
            with table.block(htm.tbody) as body:
                for path, content_hash in entries:
                    entry = recorded.hashes.get(content_hash)
                    sha3_256 = attestable.path_sha3_256(recorded, path)
                    digest = f"sha3-256:{sha3_256}" if (sha3_256 is not None) else "Not recorded"
                    swhid = attestable.path_swhid_dir(recorded, path)
                    body.tr[
                        htm.td[htm.code(".atr-word-wrap")[path]],
                        htm.td(".text-end.text-nowrap")[str(entry.size) if (entry is not None) else "Unknown"],
                        htm.td[htm.code(".atr-word-wrap.user-select-all")[digest]],
                        htm.td[htm.code(".atr-word-wrap.user-select-all")[swhid or "Not recorded"]],
                    ]
