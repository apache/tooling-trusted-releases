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
import urllib.parse
from collections.abc import Sequence
from typing import Literal

import htpy
import quart

import atr.blueprints.get as get
import atr.db as db
import atr.db.interaction as interaction
import atr.errors as errors
import atr.form as form
import atr.htm as htm
import atr.models.distribution as distribution
import atr.models.safe as safe
import atr.models.sql as sql
import atr.post as post
import atr.render as render
import atr.shared as shared
import atr.strings as strings
import atr.template as template
import atr.util as util
import atr.web as web


@get.typed
async def automate(
    session: web.Committer,
    _distribution: Literal["distribution/automate"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> str:
    """
    URL: /distribution/automate/<project_key>/<version>
    """
    await session.prevent_confusing_ui_display(project_key)
    return await _automate_form_page(project_key, version_key, staging=False)


@get.typed
async def list_get(
    session: web.Public,
    _distribution: Literal["distribution/list"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> web.WerkzeugResponse | str:
    """
    URL: /distribution/list/<project_key>/<version_key>

    audit_guidance Public during the vote, otherwise any committer, so does not check project access
    """
    release = await _list_release(project_key, version_key)
    if session is None:
        if release.phase != sql.ReleasePhase.RELEASE_CANDIDATE:
            redirect_url = util.as_url(list_get, project_key=str(project_key), version_key=str(version_key))
            return quart.redirect(f"/auth?login={urllib.parse.quote(redirect_url, safe='')}")
        return await _list_staged_page(release, project_key, version_key, editable=False)
    if release.phase == sql.ReleasePhase.RELEASE_PREVIEW:
        return await _list_finish_page(session, release, project_key, version_key)
    editable = release.phase == sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT
    return await _list_staged_page(release, project_key, version_key, editable=editable)


@get.typed
async def record(
    session: web.Committer,
    _distribution: Literal["distribution/record"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> str:
    """
    URL: /distribution/record/<project_key>/<version_key>
    """
    await session.prevent_confusing_ui_display(project_key)
    return await _record_form_page(project_key, version_key, staging=False)


@get.typed
async def stage_automate(
    session: web.Committer,
    _distribution: Literal["distribution/stage/automate"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> str:
    """
    URL: /distribution/stage/automate/<project_key>/<version_key>
    """
    await session.prevent_confusing_ui_display(project_key)
    return await _automate_form_page(project_key, version_key, staging=True)


@get.typed
async def stage_record(
    session: web.Committer,
    _distribution: Literal["distribution/stage/record"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> str:
    """
    URL: /distribution/stage/record/<project_key>/<version_key>
    """
    await session.prevent_confusing_ui_display(project_key)
    return await _record_form_page(project_key, version_key, staging=True)


@get.typed
async def stage_repository(
    session: web.Committer,
    _distribution: Literal["distribution/stage/repository"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> str:
    """
    URL: /distribution/stage/repository/<project_key>/<version_key>
    """
    await session.prevent_confusing_ui_display(project_key)
    return await stage_repository_page(project_key, version_key)


async def stage_repository_page(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    found: Sequence[distribution.StagedRepository] | None = None,
) -> str:
    """The page for recording a staging repository, with what was found in it once it has been read."""
    release = await shared.distribution.release_validated(project_key, version_key, staging=True)
    title = "Record from a staging repository"
    if await interaction.release_distribution_checks_held(release):
        return await _held_page(project_key, version_key, [title], staging=True)

    block = htm.Block()
    render.html_nav_phase(block, str(project_key), str(version_key), staging=True)
    block.h1[title]
    block.p[
        "ATR reads what a closed staging repository holds, and records each package as a staged distribution of ",
        htm.strong[f"{project_key}-{version_key}"],
        ". After the vote, ATR looks for those packages on Maven Central before the release can be announced.",
    ]
    rows = await _list_distributions(release)
    recorded = sorted({row.staging_repository for row in rows if row.staging_repository})
    if recorded:
        block.div(".alert.alert-info")[
            htm.p(".mb-1")["Already recorded from:"],
            htm.ul(".mb-1")[*[htm.li[htm.a(href=url)[url]] for url in recorded]],
            htm.p(".mb-0")["Recording again replaces the packages recorded from these."],
        ]
    project, version = str(project_key), str(version_key)
    if found is None:
        await form.render_block(
            block,
            model_cls=shared.distribution.StagingRepositoryForm,
            submit_label="Find packages",
            cancel_url=util.as_url(list_get, project_key=project, version_key=version),
        )
    else:
        await form.render_block(
            block,
            model_cls=shared.distribution.StagingRepositoryRecordForm,
            action=util.as_url(post.distribution.stage_repository_record, project_key=project, version_key=version),
            form_classes=".mb-4",
            submit_label="Record these packages",
            cancel_url=util.as_url(stage_repository, project_key=project, version_key=version),
            defaults={"repositories": "\n".join(repository.url for repository in found)},
            empty=True,
        )
        _stage_repository_found(block, found)
    return await template.blank(title, content=block.collect())


async def _automate_form_page(project: safe.ProjectKey, version: safe.VersionKey, staging: bool) -> str:
    """Helper to render the distribution automation form page."""
    release = await shared.distribution.release_validated(project, version, staging=staging)
    if staging and release.is_embargoed:
        raise errors.ASFQuartException("Embargoed releases cannot be distributed to staging", errorcode=403)
    title = "Create a staging distribution" if staging else "Create a distribution"
    if await interaction.release_distribution_checks_held(release):
        return await _held_page(project, version, [title], staging=staging)

    block = htm.Block()
    render.html_nav_phase(block, str(project), str(version), staging=staging)

    block.h1[title]

    if (not staging) and release.is_embargoed:
        _render_embargo_banner(block)

    block.p[
        "Create a distribution of ",
        htm.strong[f"{project}-{version}"],
        " using the form below.",
    ]
    block.p[
        "You can also ",
        htm.a(href=util.as_url(list_get, project_key=str(project), version_key=str(version)))[
            "view the distribution list"
        ],
        ".",
    ]
    if (not staging) and await shared.keyserver.setting_on(str(project)):
        block.p[
            "Maven Central rejects a deployment unless it can fetch every signing key from a public keyserver. "
            "If the finish page shows ",
            htm.strong["Keyserver uploads"],
            ", wait until every key there is visible before you choose Maven Central.",
        ]

    # Determine the action based on staging
    action = (
        util.as_url(post.distribution.stage_automate_selected, project_key=str(project), version_key=str(version))
        if staging
        else util.as_url(post.distribution.automate_selected, project_key=str(project), version_key=str(version))
    )

    # Render the distribution form
    form_html = await form.render(
        model_cls=shared.distribution.DistributionAutomateForm,
        submit_label="Distribute",
        action=action,
        defaults={"package": str(project), "version": str(version)},
    )
    block.append(form_html)

    return await template.blank(title, content=block.collect())


async def _delete_form(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, dist: sql.Distribution
) -> htm.Element:
    return await form.render(
        model_cls=shared.distribution.DeleteForm,
        action=util.as_url(post.distribution.delete, project_key=str(project_key), version_key=str(version_key)),
        form_classes=".d-inline-block.m-0",
        submit_classes="btn-outline-danger btn-sm",
        submit_label="Delete",
        empty=True,
        defaults={
            "release_key": dist.release_key,
            "platform": shared.distribution.DistributionPlatform.from_sql(dist.platform),
            "owner_namespace": dist.owner_namespace or "",
            "package": dist.package,
            "version": dist.version,
        },
        confirm=("Are you sure you want to delete this distribution? This cannot be undone."),
    )


async def _held_page(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, heading: Sequence[htm.Element | str], *, staging: bool
) -> str:
    block = htm.Block()
    render.html_nav_phase(block, str(project_key), str(version_key), staging=staging)
    block.h1[*heading]
    block.div(".p-3.mb-4.bg-danger-subtle.border.border-danger.rounded")[shared.distribution.CHECKS_HELD_MESSAGE]
    title = f"Distributions for {project_key!s} {version_key!s}"
    return await template.blank(title, content=block.collect())


def _list_actions(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, rows: Sequence[sql.Distribution], *, is_admin: bool
) -> htm.Element:
    project, version = str(project_key), str(version_key)
    actions: list[htm.Element] = []
    if any(dist.is_outstanding for dist in rows):
        actions.append(
            htm.form(
                ".d-inline-block.m-0.me-2",
                method="post",
                action=util.as_url(post.distribution.check_all, project_key=project, version_key=version),
            )[form.csrf_input(), htpy.button(".btn.btn-primary", type="submit")["Check all now"]]
        )
    actions.append(
        htm.a(".btn.btn-secondary.me-2", href=util.as_url(record, project_key=project, version_key=version))[
            "Record another distribution" if rows else strings.VERIFY_DISTRIBUTION_BUTTON
        ]
    )
    if is_admin:
        actions.append(
            htm.a(".btn.btn-secondary.me-2", href=util.as_url(automate, project_key=project, version_key=version))[
                "Automated distributions"
            ]
        )
    return htm.div(".mb-4")[*actions]


async def _list_distributions(release: sql.Release) -> Sequence[sql.Distribution]:
    async with db.session() as data:
        return await data.distribution(release_key=release.key).all()


async def _list_finish_page(
    session: web.Committer, release: sql.Release, project_key: safe.ProjectKey, version_key: safe.VersionKey
) -> str:
    if await interaction.release_distribution_checks_held(release):
        heading = ["Third-party distribution list for ", htm.em[f"{project_key!s}-{version_key!s}"]]
        return await _held_page(project_key, version_key, heading, staging=False)
    rows = sorted(shared.distribution.release_rows(await _list_distributions(release)), key=_list_sort_key)
    tasks = await _list_tasks(release)

    block = htm.Block()
    render.html_nav_phase(block, str(project_key), str(version_key), staging=False)
    block.h1["Third-party distribution list for ", htm.em[f"{project_key!s}-{version_key!s}"]]
    if release.is_embargoed:
        _render_embargo_banner(block)
    if tasks:
        block.append(
            shared.distribution.render_distribution_tasks(
                tasks, util.as_url(list_get, project_key=str(project_key), version_key=str(version_key))
            )
        )
    block.p[shared.distribution.summary(rows)]
    block.div(".alert.alert-warning.mb-4", role="alert")[
        htm.p(".fw-semibold.mb-1")["NOTE:"],
        htm.p(".mb-1")[
            "Tools to distribute to third-party platforms automatically are still being developed, "
            "you must do this manually at present, if required. ATR looks for the packages listed here, "
            "and you can record any others with the button below.",
        ],
    ]
    block.append(_list_actions(project_key, version_key, rows, is_admin=session.is_admin))

    not_found = [dist for dist in rows if dist.is_outstanding]
    ignored = [dist for dist in rows if dist.status == sql.DistributionStatus.IGNORED]
    found = [dist for dist in rows if dist.status == sql.DistributionStatus.FOUND]
    if not_found:
        block.h2["Not found"]
        block.append(_list_not_found(project_key, version_key, not_found))
    if ignored:
        block.append(_list_ignored(project_key, version_key, ignored))
    if found:
        block.append(await _list_found(project_key, version_key, found))

    title = f"Distribution list for {project_key!s} {version_key!s}"
    return await template.blank(title, content=block.collect())


async def _list_found(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, found: Sequence[sql.Distribution]
) -> htm.Element:
    table_rows = []
    for dist in found:
        table_rows.append(
            htm.tr[
                htm.td[dist.platform.value.name],
                htm.td[_list_package(dist)],
                htm.td[_list_version(dist)],
                htm.td[util.format_datetime(dist.upload_date) if dist.upload_date else "-"],
                htm.td[util.format_datetime(dist.last_checked) if dist.last_checked else "-"],
                htm.td(".text-end")[await _delete_form(project_key, version_key, dist)],
            ]
        )
    return htm.details(".mb-3.rounded", open=True)[
        htm.summary[htm.span(".badge.bg-secondary.me-2.font-monospace")[str(len(found))], "Found"],
        htm.table(".table.table-sm.table-bordered.table-striped.mt-2")[
            htm.thead[
                htm.tr[
                    htm.th["Platform"],
                    htm.th["Package"],
                    htm.th["Version"],
                    htm.th["Uploaded"],
                    htm.th["Last checked"],
                    htm.th[""],
                ]
            ],
            htm.tbody[*table_rows],
        ],
    ]


def _list_ignored(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, ignored: Sequence[sql.Distribution]
) -> htm.Element:
    action = util.as_url(post.distribution.unignore, project_key=str(project_key), version_key=str(version_key))
    table_rows = [
        htm.tr[
            htm.td[dist.platform.value.name],
            htm.td[_list_package(dist)],
            htm.td[htm.code[dist.version]],
            htm.td[dist.ignored_reason or "-"],
            htm.td[dist.ignored_by or "-"],
            htm.td(".text-end")[
                htm.form(".d-inline-block.m-0", method="post", action=action)[
                    *_list_row_inputs(dist),
                    htpy.button(".btn.btn-sm.btn-outline-secondary", type="submit")["Stop ignoring"],
                ]
            ],
        ]
        for dist in ignored
    ]
    return htm.details(".mb-3.rounded", open=True)[
        htm.summary[htm.span(".badge.bg-secondary.me-2.font-monospace")[str(len(ignored))], "Ignored"],
        htm.table(".table.table-sm.table-bordered.table-striped.mt-2")[
            htm.thead[
                htm.tr[
                    htm.th["Platform"],
                    htm.th["Package"],
                    htm.th["Version"],
                    htm.th["Reason"],
                    htm.th["Ignored by"],
                    htm.th[""],
                ]
            ],
            htm.tbody[*table_rows],
        ],
    ]


def _list_nav(
    block: htm.Block, release: sql.Release, project_key: safe.ProjectKey, version_key: safe.VersionKey
) -> None:
    project, version = str(project_key), str(version_key)
    if release.phase != sql.ReleasePhase.RELEASE_CANDIDATE:
        render.html_nav_phase(block, project, version, staging=True)
        return
    # Imported here because atr.get.vote imports this module
    import atr.get.vote as vote

    render.html_nav(
        block,
        util.as_url(vote.selected, project_key=project, version_key=version),
        back_anchor=f"Vote {project} {version}",
        phase="VOTE",
    )


def _list_not_found(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, not_found: Sequence[sql.Distribution]
) -> htm.Element:
    project, version = str(project_key), str(version_key)
    version_action = util.as_url(post.distribution.change_version, project_key=project, version_key=version)
    ignore_action = util.as_url(post.distribution.ignore, project_key=project, version_key=version)
    table_rows = []
    for index, dist in enumerate(not_found):
        change = htm.details[
            htm.summary["Change"],
            htm.form(".mt-2", method="post", action=version_action)[
                *_list_row_inputs(dist),
                htpy.label(".form-label", for_=f"distribution-version-{index}")["Version"],
                htm.div(".input-group.input-group-sm.mb-3")[
                    htpy.input(
                        ".form-control.font-monospace",
                        type="text",
                        name="new_version",
                        id=f"distribution-version-{index}",
                        value=dist.version,
                        required=True,
                    ),
                    htpy.button(".btn.btn-outline-primary", type="submit")["Save and check"],
                ],
            ],
            htm.form(method="post", action=ignore_action)[
                *_list_row_inputs(dist),
                htpy.label(".form-label", for_=f"distribution-reason-{index}")[
                    "Reason",
                    htm.span(".text-danger.ms-1", aria_hidden="true")["*"],
                    htm.span(".visually-hidden")["(required)"],
                ],
                htm.div(".input-group.input-group-sm")[
                    htpy.input(
                        ".form-control", type="text", name="reason", id=f"distribution-reason-{index}", required=True
                    ),
                    htpy.button(".btn.btn-outline-secondary", type="submit")["Ignore for this release"],
                ],
            ],
        ]
        package: list[htm.Element | str] = [*_list_package(dist)]
        if dist.staging_repository:
            package.append(
                htm.div(".small.text-muted")[
                    "Staged in ", htm.a(href=dist.staging_repository)[dist.staging_repository.rpartition("/")[2]]
                ]
            )
        elif dist.is_staged and dist.upload_date:
            package.append(htm.div(".small.text-muted")[f"Staged {util.format_datetime(dist.upload_date)}"])
        table_rows.append(
            htm.tr[
                htm.td[dist.platform.value.name],
                htm.td[package],
                htm.td[htm.code[dist.version]],
                htm.td[util.format_datetime(dist.last_checked) if dist.last_checked else "Not yet checked"],
                htm.td[change],
            ]
        )
    return htm.table(".table.table-sm.table-bordered.table-striped")[
        htm.thead[htm.tr[htm.th["Platform"], htm.th["Package"], htm.th["Version"], htm.th["Last checked"], htm.th[""]]],
        htm.tbody[*table_rows],
    ]


def _list_package(dist: sql.Distribution) -> list[htm.Element | str]:
    package: list[htm.Element | str] = [htm.code[dist.package]]
    if dist.owner_namespace:
        package = [htm.code[dist.owner_namespace], " ", *package]
    if dist.checksum:
        # In full, as it's there to be compared with the platform's own
        package.append(htm.div(".small.text-muted.text-break")["Checksum ", htm.code[dist.checksum]])
    return package


async def _list_release(project_key: safe.ProjectKey, version_key: safe.VersionKey) -> sql.Release:
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            errors.ASFQuartException(errors.RELEASE_NOT_FOUND, errorcode=404)
        )
    listed = {
        sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
        sql.ReleasePhase.RELEASE_CANDIDATE,
        sql.ReleasePhase.RELEASE_PREVIEW,
    }
    if release.phase not in listed:
        raise errors.ASFQuartException(errors.RELEASE_NOT_FOUND, errorcode=404)
    return release


def _list_row_inputs(dist: sql.Distribution) -> list[htm.Element | htm.VoidElement]:
    return [
        form.csrf_input(),
        htpy.input(
            type="hidden", name="platform", value=shared.distribution.DistributionPlatform.from_sql(dist.platform).value
        ),
        htpy.input(type="hidden", name="owner_namespace", value=dist.owner_namespace),
        htpy.input(type="hidden", name="package", value=dist.package),
        htpy.input(type="hidden", name="version", value=dist.version),
    ]


def _list_sort_key(dist: sql.Distribution) -> tuple[str, str, str, str]:
    return (dist.platform.value.name, dist.owner_namespace, dist.package, dist.version)


async def _list_staged(
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    distributions: Sequence[sql.Distribution],
    *,
    editable: bool,
) -> htm.Element:
    table_rows = []
    for dist in sorted(distributions, key=_list_sort_key):
        cells = [
            htm.td[dist.platform.value.name],
            htm.td[_list_package(dist)],
            htm.td[_list_version(dist)],
            htm.td[_list_staged_state(dist)],
        ]
        if editable:
            cells.append(htm.td(".text-end")[await _delete_form(project_key, version_key, dist)])
        table_rows.append(htm.tr[*cells])
    headings = [htm.th["Platform"], htm.th["Package"], htm.th["Version"], htm.th["State"]]
    if editable:
        headings.append(htm.th[""])
    return htm.table(".table.table-sm.table-bordered.table-striped.mt-2")[
        htm.thead[htm.tr[*headings]],
        htm.tbody[*table_rows],
    ]


async def _list_staged_page(
    release: sql.Release, project_key: safe.ProjectKey, version_key: safe.VersionKey, *, editable: bool
) -> str:
    distributions = await _list_distributions(release)
    if release.phase == sql.ReleasePhase.RELEASE_CANDIDATE:
        # Voters have nothing to look at for a package that will only exist once released
        distributions = [dist for dist in distributions if dist.status != sql.DistributionStatus.DECLARED]
    project, version = str(project_key), str(version_key)

    block = htm.Block()
    _list_nav(block, release, project_key, version_key)
    block.h1["Third-party distribution list for ", htm.em[f"{project}-{version}"]]
    if editable and (tasks := await _list_tasks(release)):
        block.append(
            shared.distribution.render_distribution_tasks(
                tasks, util.as_url(list_get, project_key=project, version_key=version)
            )
        )
    block.p[_list_staged_summary(distributions)]
    if editable:
        block.div(".mb-4")[
            htm.a(".btn.btn-primary.me-2", href=util.as_url(stage_record, project_key=project, version_key=version))[
                strings.VERIFY_DISTRIBUTION_BUTTON
            ],
            htm.a(
                ".btn.btn-outline-primary",
                href=util.as_url(stage_repository, project_key=project, version_key=version),
            )["Record from a staging repository"],
        ]
    await _list_staged_repositories(
        block, project_key, version_key, [dist for dist in distributions if dist.staging_repository]
    )
    others = [dist for dist in distributions if not dist.staging_repository]
    if others:
        block.append(await _list_staged(project_key, version_key, others, editable=editable))

    title = f"Distribution list for {project} {version}"
    return await template.blank(title, content=block.collect())


async def _list_staged_repositories(
    block: htm.Block,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    distributions: Sequence[sql.Distribution],
) -> None:
    # A staging repository can hold hundreds of packages, so each starts collapsed
    repositories: dict[str, list[sql.Distribution]] = {}
    for dist in distributions:
        repositories.setdefault(dist.staging_repository or "", []).append(dist)
    for url, packages in sorted(repositories.items()):
        # Recording from a repository again replaces its packages, so they have no delete button
        block.details(".mb-3.rounded")[
            htm.summary[
                htm.span(".badge.bg-secondary.me-2.font-monospace")[str(len(packages))],
                "Recorded from ",
                htm.a(href=url)[url.rpartition("/")[2]],
            ],
            await _list_staged(project_key, version_key, packages, editable=False),
        ]


def _list_staged_state(dist: sql.Distribution) -> str:
    match dist.status:
        case sql.DistributionStatus.CHECKING:
            return "Being checked"
        case sql.DistributionStatus.DECLARED:
            return "Release only"
        case sql.DistributionStatus.FOUND:
            return f"Staged {util.format_datetime(dist.upload_date)}" if dist.upload_date else "Staged"
        case sql.DistributionStatus.IGNORED:
            return "Ignored"


def _list_staged_summary(distributions: Sequence[sql.Distribution]) -> str:
    if not distributions:
        return "No third-party distributions are recorded for this release."
    staged = sum(1 for dist in distributions if dist.status == sql.DistributionStatus.FOUND)
    parts = [f"{staged} of {util.plural(len(distributions), 'distribution', include_count=True)} staged"]
    if checking := sum(1 for dist in distributions if dist.status == sql.DistributionStatus.CHECKING):
        parts.append(f"{checking} being checked")
    if declared := sum(1 for dist in distributions if dist.status == sql.DistributionStatus.DECLARED):
        parts.append(f"{declared} release only")
    return ", ".join(parts) + "."


async def _list_tasks(release: sql.Release) -> Sequence[sql.Task]:
    via = sql.validate_instrumented_attribute
    phase = "compose" if release.phase == sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT else "finish"
    async with db.session() as data:
        tasks = (
            await data.task(
                project_key=release.project_key,
                version_key=release.version,
                revision_number=release.latest_revision_number,
                task_type=sql.TaskType.DISTRIBUTION_WORKFLOW,
                _workflow=True,
            )
            .order_by(sql.sqlmodel.desc(via(sql.Task.started)))
            .all()
        )
    return [
        task
        for task in tasks
        if (task.task_args.get("phase") == phase)
        and (
            (task.status in [sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE, sql.TaskStatus.FAILED])
            or (task.workflow and (task.workflow.status in ["in-progress", "failed"]))
        )
    ]


def _list_version(dist: sql.Distribution) -> htm.Element:
    linked = (dist.web_url is not None) and dist.web_url.startswith("https://")
    return htm.a(href=dist.web_url)[htm.code[dist.version]] if linked else htm.code[dist.version]


async def _record_form_page(project: safe.ProjectKey, version: safe.VersionKey, staging: bool) -> str:
    """Helper to render the distribution recording form page."""
    release = await shared.distribution.release_validated(project, version, staging=staging)
    title = "Record a staging third-party distribution" if staging else "Record a third-party distribution"
    if await interaction.release_distribution_checks_held(release):
        return await _held_page(project, version, [title], staging=staging)

    block = htm.Block()
    render.html_nav_phase(block, str(project), str(version), staging=staging)

    block.h1[title]

    if (not staging) and release.is_embargoed:
        _render_embargo_banner(block)

    block.p[
        "This form allows you to record a distribution of ",
        htm.strong[f"{project}-{version}"],
        " to third-party distribution channels. ATR will verify that this distribution exists before ",
        "recording it.",
    ]
    block.p[
        "You can also view the ",
        htm.a(href=util.as_url(list_get, project_key=str(project), version_key=str(version)))[
            "list of recorded distributions"
        ],
        ".",
    ]

    # Determine the action based on staging
    action = (
        util.as_url(post.distribution.stage_record_selected, project_key=str(project), version_key=str(version))
        if staging
        else util.as_url(post.distribution.record_selected, project_key=str(project), version_key=str(version))
    )

    # Staging only works for some platforms, so don't offer the others on a stage form (#1263)
    enum_filter_include = None
    if staging:
        stageable = [
            shared.distribution.DistributionPlatform.from_sql(platform).value
            for platform in shared.distribution.STAGEABLE_PLATFORMS
        ]
        enum_filter_include = {"platform": stageable}

    # Render the distribution form
    form_html = await form.render(
        model_cls=shared.distribution.DistributionRecordForm,
        submit_label="Confirm distribution",
        action=action,
        defaults={"package": str(project), "version": str(version)},
        enum_filter_include=enum_filter_include,
        # Only the API returns the details of a distribution
        skip=["details"],
    )
    block.append(shared.distribution.html_platform_fields())
    block.append(form_html)

    return await template.blank(title, content=block.collect(), javascripts=["distribution-platform-fields"])


def _render_embargo_banner(block: htm.Block) -> None:
    block.div(".p-3.mb-4.bg-danger-subtle.border.border-danger.rounded")[
        "This is an expedited security release, and is embargoed. Distributing on third party platforms"
        " makes the release files public, which breaks the embargo. Please ensure that you have the"
        " authority to lift the embargo before distributing. This action is not reversible."
    ]


def _stage_repository_found(block: htm.Block, found: Sequence[distribution.StagedRepository]) -> None:
    for repository in found:
        block.h2[repository.url.rpartition("/")[2]]
        block.p[
            f"{util.plural(len(repository.packages), 'package', include_count=True)} in ",
            htm.a(href=repository.url)[repository.url],
            ".",
        ]
        groups: dict[str, list[distribution.StagedPackage]] = {}
        for package in repository.packages:
            groups.setdefault(str(package.owner_namespace), []).append(package)
        for namespace, packages in sorted(groups.items()):
            block.details(".mb-2", open=len(repository.packages) <= 50)[
                htm.summary[htm.code[namespace], f" ({len(packages)})"],
                htm.ul[*[htm.li[htm.code[f"{package.package} {package.version}"]] for package in packages]],
            ]
        if repository.unrecordable:
            block.div(".alert.alert-warning")[
                htm.p(".mb-1")[
                    "These are left out, as their names contain characters that ATR does not accept in a package name:"
                ],
                htm.ul(".mb-0")[*[htm.li[htm.code[item]] for item in repository.unrecordable]],
            ]
