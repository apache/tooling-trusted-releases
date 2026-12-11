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
from typing import TYPE_CHECKING, Any, Final, Literal

import quart
import sqlalchemy.exc

import atr.blueprints.post as post
import atr.config as config
import atr.constants as constants
import atr.db as db
import atr.db.interaction as interaction
import atr.get as get
import atr.log as log
import atr.models.distribution as distribution
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.unsafe as unsafe
import atr.notify as notify
import atr.purl as purl
import atr.sessions as sessions
import atr.shared as shared
import atr.storage as storage
import atr.strings as strings
import atr.util as util
import atr.web as web

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


@post.typed
async def add_project(
    session: web.Committer,
    _project_add: Literal["project/add"],
    committee_key: safe.CommitteeKey,
    project_form: shared.projects.AddProjectForm,
) -> web.WerkzeugResponse:
    """
    URL: /project/add/<committee_key>
    """
    display_name = project_form.display_name
    project_key = project_form.key

    if committee_key != project_form.committee_key:
        raise ValueError(f"Invalid committee key: {committee_key}")

    async with storage.write(session) as write:
        try:
            if session.is_admin:
                wacm = write.as_committee_admin(str(committee_key))
            else:
                wacm = write.as_committee_member(str(committee_key))
            await wacm.project.create(display_name, project_key)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.add_project, committee_key=str(committee_key), error=f"Error adding project: {e}"
            )

    return await session.redirect(
        get.projects.view, project_key=str(project_key), success=f"Project '{display_name}' added successfully."
    )


@post.typed
async def advanced(
    session: web.Committer,
    _project_advanced: Literal["project/advanced"],
    project_key: safe.ProjectKey,
    restrictions_form: shared.projects.UploadRestrictionsForm,
) -> web.WerkzeugResponse:
    """
    URL: /project/advanced/<project_key>
    """
    async with storage.write(session) as write:
        try:
            wacm = await _write_as_committee_member(write, session, project_key)
            await wacm.project.upload_restrictions_set(
                project_key,
                restrictions_form.workflow_path_list(),
                restrictions_form.stored_ref_type(),
                restrictions_form.ref_pattern_list(),
            )
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.advanced, project_key=str(project_key), error=f"Error saving the restrictions: {e}"
            )
    return await session.redirect(
        get.projects.advanced, project_key=str(project_key), success="GitHub OIDC restrictions saved."
    )


@post.typed
async def archive(
    session: web.Committer,
    _project_archive: Literal["project/archive"],
    project_key: safe.ProjectKey,
    request_approval_form: shared.projects.RequestApprovalForm,
) -> web.WerkzeugResponse:
    """
    URL: /project/archive/<project_key>
    """
    return await _request_approval(session, project_key, sql.ApprovalAction.ARCHIVE, request_approval_form.explanation)


@post.typed
async def complete_approval(
    session: web.Committer,
    _project_complete_approval: Literal["project/complete-approval"],
    complete_approval_request_form: shared.projects.CompleteApprovalRequest,
) -> web.WerkzeugResponse:
    """
    URL: /project/complete-approval
    """
    approval_request_id = complete_approval_request_form.approval_request_id
    async with db.session() as data:
        approval = await data.approval_request(id=approval_request_id).get()
    if approval is None:
        return await session.redirect(get.projects.projects, error="Approval request not found.")
    if (approval.status != sql.ApprovalStatus.APPROVED) or (approval.project_key is None):
        return await session.redirect(get.projects.projects, error="This approval request is not ready to complete.")

    project_key = safe.ProjectKey(approval.project_key)
    async with db.session() as data:
        project = await data.project(key=str(project_key), _releases=True).get()
        if (project is None) or (project.committee is None):
            return await session.redirect(get.projects.projects, error=f"Project '{project_key}' not found.")
        active_siblings = len(
            await data.project(
                committee_key=project.committee.key, status=sql.ProjectStatus.ACTIVE, _committee=False
            ).all()
        )
        eligibility_error = interaction.project_action_eligibility_error(
            project, approval.action, active_siblings, completing=True, requested_at=approval.requested_at
        )
        if eligibility_error is not None:
            return await session.redirect(get.projects.projects, error=eligibility_error)
        draft_versions = [
            safe.VersionKey(r.version)
            for r in project.releases_including_embargoed
            if r.phase == sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT
        ]

    try:
        await _complete_action(session, approval.action, project_key, draft_versions, approval_request_id)
    except storage.AccessError as e:
        return await session.redirect(get.projects.projects, error=f"Error completing {approval.action.value}: {e}")

    await notify.user(
        approval.requested_by,
        f"Project {project_key} was {approval.action.value}d after CAP approval.",
        sql.NotificationLevel.INFO,
    )
    return await session.redirect(
        get.projects.projects, success=f"Project '{project_key}' {approval.action.value}d successfully."
    )


@post.typed
async def delete(
    session: web.Committer,
    _project_delete: Literal["project/delete"],
    project_key: safe.ProjectKey,
    request_approval_form: shared.projects.RequestApprovalForm,
) -> web.WerkzeugResponse:
    """
    URL: /project/delete/<project_key>
    """
    return await _request_approval(session, project_key, sql.ApprovalAction.DELETE, request_approval_form.explanation)


@post.typed
async def keyserver(
    session: web.Committer,
    _project_keyserver: Literal["project/keyserver"],
    project_key: safe.ProjectKey,
    keyserver_form: shared.projects.KeyserverUploadForm,
) -> web.WerkzeugResponse:
    async with storage.write(session) as write:
        try:
            wacm = await write.as_project_committee_member(project_key)
            await wacm.project.keyserver_upload_set(project_key, keyserver_form.enabled)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.advanced, project_key=str(project_key), error=f"Error saving the keyserver setting: {e}"
            )
    return await session.redirect(
        get.projects.advanced, project_key=str(project_key), success="Keyserver setting saved."
    )


@post.typed
async def unarchive(
    session: web.Committer,
    _project_unarchive: Literal["project/unarchive"],
    project_key: safe.ProjectKey,
    request_approval_form: shared.projects.RequestApprovalForm,
) -> web.WerkzeugResponse:
    """
    URL: /project/unarchive/<project_key>
    """
    return await _request_approval(
        session, project_key, sql.ApprovalAction.UNARCHIVE, request_approval_form.explanation
    )


@post.typed
async def view(
    session: web.Committer,
    _projects: Literal["projects"],
    name: unsafe.UnsafeStr,
    project_form: shared.projects.ProjectViewForm,
) -> web.WerkzeugResponse:
    """
    URL: /projects/<name>
    """
    project_key = project_form.project_key
    synced_type = await _asf_yaml_update_type(project_key)
    response = await _VIEW_HANDLERS[type(project_form)](session, project_form)
    # A save marks the project as manually updated, so the change in
    # state tells us the edit went in - and that the next push may well undo it
    if (synced_type is not None) and (await _asf_yaml_update_type(project_key) is None):
        notice = (
            strings.ASF_YAML_FULL_SYNC_NOTICE
            if (synced_type == sql.UpdateType.ASFYAML_FULL)
            else strings.ASF_YAML_SYNC_NOTICE
        )
        await quart.flash(notice, "warning")
    return response


async def _add_expected_packages(
    session: web.Committer,
    project_key: safe.ProjectKey,
    packages: list[distribution.ExpectedPackage],
) -> web.WerkzeugResponse:
    if not packages:
        return await _expected_distributions_redirect(session, project_key, error="At least one package is required.")

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            added = await warm.distributions.expected_add(project_key, packages)
        except storage.AccessError as e:
            return await _expected_distributions_redirect(session, project_key, error=f"Error adding packages: {e}")

    if added == 0:
        return await _expected_distributions_redirect(session, project_key, error="Those are already expected.")
    noun = util.plural(added, "package", include_count=True)
    return await _expected_distributions_redirect(session, project_key, success=f"{noun} added.")


async def _asf_yaml_update_type(project_key: safe.ProjectKey) -> sql.UpdateType | None:
    async with db.session() as data:
        project = await data.project(key=str(project_key)).get()
    if (project is None) or (not project.is_synced_from_asf_yaml):
        return None
    return project.update_type


async def _complete_action(
    session: web.Committer,
    action: sql.ApprovalAction,
    project_key: safe.ProjectKey,
    draft_versions: list[safe.VersionKey],
    approval_request_id: int,
) -> None:
    async with storage.write(session) as write:
        wacm = await _write_as_committee_member(write, session, project_key)
        if action == sql.ApprovalAction.DELETE:
            await wacm.project.delete(project_key, approval_request_id)
            return
        if action == sql.ApprovalAction.UNARCHIVE:
            await wacm.project.unarchive(project_key, approval_request_id)
            return
        for version in draft_versions:
            try:
                await wacm.release.delete(project_key, version)
            except storage.AccessError as e:
                if e.status != 404:
                    raise
        await wacm.project.archive(project_key, approval_request_id)


async def _expected_distributions_redirect(
    session: web.Committer, project_key: safe.ProjectKey, *, success: str | None = None, error: str | None = None
) -> web.WerkzeugResponse:
    return await session.redirect(
        get.projects.view,
        project_key=str(project_key),
        tab="third-party-distribution",
        success=success,
        error=error,
    )


async def _persist_approval(
    session: web.Committer,
    wacm: storage.WriteAsCommitteeMember,
    project_key: safe.ProjectKey,
    committee_key: str,
    action: sql.ApprovalAction,
    cap_question_id: int,
    closes_at: datetime.datetime,
) -> web.WerkzeugResponse:
    try:
        await wacm.project.request_approval(project_key, action, cap_question_id, closes_at)
    except storage.AccessError as e:
        log.warning(f"Concurrent CAP request for {project_key} lost. CAP question {cap_question_id} abandoned")
        return await session.redirect(get.projects.projects, error=str(e))
    except sqlalchemy.exc.SQLAlchemyError:
        log.exception(f"Failed to record CAP approval for {project_key}. CAP question {cap_question_id} abandoned")
        return await session.redirect(
            get.projects.projects, error="Could not record the CAP approval vote. Please contact an administrator."
        )

    return await session.redirect(
        get.projects.projects,
        success=(
            f"Approval vote created for the {committee_key} PMC (CAP #{cap_question_id}, closes "
            f"{closes_at.strftime('%Y-%m-%d %H:%M UTC')}). ATR will mark it ready to complete once it passes."
        ),
    )


async def _process_add_category(
    session: web.Committer, add_category_form: shared.projects.AddCategoryForm
) -> web.WerkzeugResponse:
    project_key = add_category_form.project_key
    category_to_add = add_category_form.category_to_add.strip()

    async with storage.write(session) as write:
        try:
            wacm = await _write_as_committee_member(write, session, project_key)
            modified = await wacm.project.category_add(project_key, category_to_add)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.view,
                project_key=str(project_key),
                tab="metadata",
                error=f"Error adding category: {e}",
            )

    if modified:
        return await session.redirect(
            get.projects.view,
            project_key=str(project_key),
            tab="metadata",
            success=f"Category '{category_to_add}' added.",
        )
    return await session.redirect(
        get.projects.view,
        project_key=str(project_key),
        tab="metadata",
        error=f"Category '{category_to_add}' already exists.",
    )


async def _process_add_expected_distributions(
    session: web.Committer, add_form: shared.projects.AddExpectedDistributionsForm
) -> web.WerkzeugResponse:
    project_key = add_form.project_key
    platform = _sql_platform(add_form.platform)
    try:
        packages = [
            distribution.ExpectedPackage(
                platform, add_form.owner_namespace, safe.PackageName(line.strip()), add_form.version_pattern
            )
            for line in add_form.packages.splitlines()
            if line.strip()
        ]
    except ValueError as e:
        return await _expected_distributions_redirect(session, project_key, error=f"Invalid package name: {e}")
    return await _add_expected_packages(session, project_key, packages)


async def _process_add_expected_purls(
    session: web.Committer, purls_form: shared.projects.AddExpectedPurlsForm
) -> web.WerkzeugResponse:
    project_key = purls_form.project_key
    try:
        packages = [purl.expected_package(line) for line in purls_form.purls.splitlines() if line.strip()]
    except ValueError as e:
        return await _expected_distributions_redirect(session, project_key, error=f"Invalid Package URL: {e}")
    return await _add_expected_packages(session, project_key, packages)


async def _process_add_language(
    session: web.Committer, add_language_form: shared.projects.AddLanguageForm
) -> web.WerkzeugResponse:
    project_key = add_language_form.project_key
    language_to_add = add_language_form.language_to_add.strip()

    async with storage.write(session) as write:
        try:
            wacm = await _write_as_committee_member(write, session, project_key)
            modified = await wacm.project.language_add(project_key, language_to_add)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.view,
                project_key=str(project_key),
                tab="metadata",
                error=f"Error adding language: {e}",
            )

    if modified:
        return await session.redirect(
            get.projects.view,
            project_key=str(project_key),
            tab="metadata",
            success=f"Language '{language_to_add}' added.",
        )
    return await session.redirect(
        get.projects.view,
        project_key=str(project_key),
        tab="metadata",
        error=f"Language '{language_to_add}' already exists.",
    )


async def _process_clear_cycle_override(
    session: web.Committer, clear_form: shared.projects.ClearCycleOverrideForm
) -> web.WerkzeugResponse:
    project_key = clear_form.project_key
    tab = _tab_from_request()
    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            await warm.policy.cycle_overrides_clear(project_key, clear_form.cycle, clear_form.field, clear_form.action)
        except storage.AccessError as e:
            return await _settings_redirect(session, project_key, tab, clear_form.cycle, error=str(e))
    return await _settings_redirect(session, project_key, tab, clear_form.cycle, success="Setting cleared.")


async def _process_compose_form(
    session: web.Committer, compose_form: shared.projects.ComposePolicyForm
) -> web.WerkzeugResponse:
    project_key = compose_form.project_key

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            if compose_form.cycle:
                await warm.policy.cycle_overrides_edit(compose_form)
            else:
                await warm.policy.edit_compose(compose_form)
        except storage.AccessError as e:
            return await _settings_redirect(
                session, project_key, "compose", compose_form.cycle, error=f"Error editing compose policy: {e}"
            )

    return await _settings_redirect(
        session, project_key, "compose", compose_form.cycle, success="Compose options saved successfully."
    )


async def _process_edit_cycle_dates_form(
    session: web.Committer, edit_form: shared.projects.EditCycleDatesForm
) -> web.WerkzeugResponse:
    project_key = edit_form.project_key

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            await warm.policy.edit_cycle_dates(edit_form)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.view,
                project_key=str(project_key),
                tab="releases",
                error=f"Error saving cycle dates: {e}",
            )
        except ValueError as e:
            return await session.redirect(get.projects.view, project_key=str(project_key), tab="releases", error=str(e))

    return await session.redirect(
        get.projects.view, project_key=str(project_key), tab="releases", success="Cycle dates saved."
    )


async def _process_edit_metadata_form(
    session: web.Committer, edit_form: shared.projects.EditMetadataForm
) -> web.WerkzeugResponse:
    project_key = edit_form.project_key

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            await warm.project.edit_metadata(edit_form)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.view,
                project_key=str(project_key),
                tab="metadata",
                error=f"Error saving metadata: {e}",
            )
        except ValueError as e:
            return await session.redirect(get.projects.view, project_key=str(project_key), tab="metadata", error=str(e))

    return await session.redirect(
        get.projects.view, project_key=str(project_key), tab="metadata", success="Metadata saved."
    )


async def _process_edit_version_scheme_form(
    session: web.Committer, edit_form: shared.projects.EditVersionSchemeForm
) -> web.WerkzeugResponse:
    project_key = edit_form.project_key

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            await warm.policy.edit_version_scheme(edit_form)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.view,
                project_key=str(project_key),
                tab="lifecycle",
                error=f"Error saving version scheme: {e}",
            )
        except ValueError as e:
            return await session.redirect(
                get.projects.view, project_key=str(project_key), tab="lifecycle", error=str(e)
            )

    unmatched = await interaction.cycle_overrides_unmatched(str(project_key))
    if unmatched:
        cycles = ", ".join(overrides.cycle for overrides in unmatched)
        await quart.flash(
            f"No release is in a cycle that these settings are for, so they apply to nothing: {cycles}."
            " Move or remove them under Release settings.",
            "warning",
        )
    return await session.redirect(
        get.projects.view, project_key=str(project_key), tab="lifecycle", success="Version scheme saved."
    )


async def _process_finish_form(
    session: web.Committer, finish_form: shared.projects.FinishPolicyForm
) -> web.WerkzeugResponse:
    project_key = finish_form.project_key

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            if finish_form.cycle:
                await warm.policy.cycle_overrides_edit(finish_form)
            else:
                await warm.policy.edit_finish(finish_form)
        except storage.AccessError as e:
            return await _settings_redirect(
                session, project_key, "finish", finish_form.cycle, error=f"Error editing finish policy: {e}"
            )

    return await _settings_redirect(
        session, project_key, "finish", finish_form.cycle, success="Finish options saved successfully."
    )


async def _process_move_cycle_overrides(
    session: web.Committer, move_form: shared.projects.MoveCycleOverridesForm
) -> web.WerkzeugResponse:
    project_key = move_form.project_key
    tab = _tab_from_request()
    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            await warm.policy.cycle_overrides_move(project_key, move_form.cycle, move_form.target)
        except storage.AccessError as e:
            return await _settings_redirect(session, project_key, tab, move_form.cycle, error=str(e))
    return await _settings_redirect(
        session, project_key, tab, move_form.target, success=f"Settings moved to {move_form.target}."
    )


async def _process_remove_category(
    session: web.Committer, remove_form: shared.projects.RemoveCategoryForm
) -> web.WerkzeugResponse:
    project_key = remove_form.project_key
    category_to_remove = remove_form.category_to_remove

    async with storage.write(session) as write:
        try:
            wacm = await _write_as_committee_member(write, session, project_key)
            modified = await wacm.project.category_remove(project_key, category_to_remove)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.view,
                project_key=str(project_key),
                tab="metadata",
                error=f"Error removing category: {e}",
            )

    if modified:
        return await session.redirect(
            get.projects.view,
            project_key=str(project_key),
            tab="metadata",
            success=f"Category '{category_to_remove}' removed.",
        )
    return await session.redirect(
        get.projects.view,
        project_key=str(project_key),
        tab="metadata",
        error=f"Category '{category_to_remove}' does not exist.",
    )


async def _process_remove_cycle_overrides(
    session: web.Committer, remove_form: shared.projects.RemoveCycleOverridesForm
) -> web.WerkzeugResponse:
    project_key = remove_form.project_key
    tab = _tab_from_request()
    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            await warm.policy.cycle_overrides_remove(project_key, remove_form.cycle)
        except storage.AccessError as e:
            return await _settings_redirect(session, project_key, tab, remove_form.cycle, error=str(e))
    return await _settings_redirect(session, project_key, tab, "", success=f"Settings for {remove_form.cycle} removed.")


async def _process_remove_expected_distribution(
    session: web.Committer, remove_form: shared.projects.RemoveExpectedDistributionForm
) -> web.WerkzeugResponse:
    project_key = remove_form.project_key

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            await warm.distributions.expected_remove(
                project_key,
                _sql_platform(remove_form.platform),
                remove_form.owner_namespace,
                remove_form.package,
                remove_form.version_pattern,
            )
        except storage.AccessError as e:
            return await _expected_distributions_redirect(session, project_key, error=f"Error removing package: {e}")

    return await _expected_distributions_redirect(
        session, project_key, success=f"{remove_form.package} is no longer expected."
    )


async def _process_remove_language(
    session: web.Committer, remove_form: shared.projects.RemoveLanguageForm
) -> web.WerkzeugResponse:
    project_key = remove_form.project_key
    language_to_remove = remove_form.language_to_remove

    async with storage.write(session) as write:
        try:
            wacm = await _write_as_committee_member(write, session, project_key)
            modified = await wacm.project.language_remove(project_key, language_to_remove)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.view,
                project_key=project_key,
                tab="metadata",
                error=f"Error removing language: {e}",
            )

    if modified:
        return await session.redirect(
            get.projects.view,
            project_key=project_key,
            tab="metadata",
            success=f"Language '{language_to_remove}' removed.",
        )
    return await session.redirect(
        get.projects.view,
        project_key=project_key,
        tab="metadata",
        error=f"Language '{language_to_remove}' does not exist.",
    )


async def _process_security_form(
    session: web.Committer, security_form: shared.projects.SecurityForm
) -> web.WerkzeugResponse:
    project_key = security_form.project_key

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            await warm.project.edit_security(security_form)
        except storage.AccessError as e:
            return await session.redirect(
                get.projects.view,
                project_key=str(project_key),
                tab="security",
                error=f"Error saving security metadata: {e}",
            )
        except ValueError as e:
            return await session.redirect(get.projects.view, project_key=str(project_key), tab="security", error=str(e))

    return await session.redirect(
        get.projects.view, project_key=str(project_key), tab="security", success="Security metadata saved."
    )


async def _process_seed_expected_distributions(
    session: web.Committer, seed_form: shared.projects.SeedExpectedDistributionsForm
) -> web.WerkzeugResponse:
    project_key = seed_form.project_key

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            added = await warm.distributions.expected_add_from_latest_release(project_key)
        except storage.AccessError as e:
            return await _expected_distributions_redirect(session, project_key, error=f"Error adding packages: {e}")

    if added == 0:
        return await _expected_distributions_redirect(session, project_key, error="Those are already expected.")
    noun = util.plural(added, "package", include_count=True)
    return await _expected_distributions_redirect(session, project_key, success=f"{noun} added.")


async def _process_vote_form(session: web.Committer, vote_form: shared.projects.VotePolicyForm) -> web.WerkzeugResponse:
    project_key = vote_form.project_key

    async with storage.write(session) as write:
        try:
            warm = await _write_as_release_manager(write, session, project_key)
            if vote_form.cycle:
                await warm.policy.cycle_overrides_edit(vote_form)
            else:
                await warm.policy.edit_vote(vote_form)
        except storage.AccessError as e:
            return await _settings_redirect(
                session, project_key, "vote", vote_form.cycle, error=f"Error editing vote policy: {e}"
            )

    return await _settings_redirect(
        session, project_key, "vote", vote_form.cycle, success="Vote options saved successfully."
    )


async def _request_approval(
    session: web.Committer, project_key: safe.ProjectKey, action: sql.ApprovalAction, explanation: str
) -> web.WerkzeugResponse:
    if not config.get().CAP_ROLE_ACCOUNT_TOKEN:
        return await session.redirect(get.projects.projects, error=strings.CAP_NOT_CONFIGURED)

    async with db.session() as data:
        match await interaction.project_ready_for_approval(project_key, action, data):
            case str() as error:
                return await session.redirect(get.projects.projects, error=error)
            case (project, committee):
                committee_key = committee.key
                display_name = project.display_name

    project_url = util.absolute_url(util.as_url(get.projects.view, project_key=str(project_key)))
    async with storage.write(session) as write:
        try:
            wacm = await _write_as_committee_member(write, session, project_key)
        except storage.AccessError as e:
            return await _request_approval_retry(explanation, f"Error requesting {action.value} approval: {e}")

        closes_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            minutes=constants.CAP_VOTE_DURATION_MINUTES
        )
        try:
            question = await util.cap_create_approval_question(
                action,
                project_key,
                display_name,
                committee_key,
                session.uid,
                closes_at,
                project_url=project_url,
                explanation=explanation,
            )
        except util.FetchError as e:
            return await _request_approval_retry(explanation, f"Could not create CAP approval vote: {e}")

        return await _persist_approval(
            session, wacm, project_key, committee_key, action, question.question_id, closes_at
        )


async def _request_approval_retry(explanation: str, error: str) -> web.WerkzeugResponse:
    # The request form is served from this same path, and picks the explanation back up from the session
    await quart.flash(error, "error")
    await sessions.form_error_put(quart.request.path, {"!explanation": {"original": explanation}})
    return quart.redirect(quart.request.path)


async def _settings_redirect(
    session: web.Committer,
    project_key: safe.ProjectKey,
    tab: str,
    cycle: str,
    *,
    success: str | None = None,
    error: str | None = None,
) -> web.WerkzeugResponse:
    # Back to the release settings tab, for the cycle that was being edited if there was one
    query = {"tab": tab, "cycle": cycle} if cycle else {"tab": tab}
    return await session.redirect(
        get.projects.view, success=success, error=error, project_key=str(project_key), **query
    )


def _sql_platform(platform: object) -> sql.DistributionPlatform:
    if not isinstance(platform, shared.distribution.DistributionPlatform):
        raise ValueError("Unknown distribution platform")
    return platform.to_sql()


def _tab_from_request() -> str:
    # The override controls sit on the release settings tabs, and go back to the one they were used on
    tab = quart.request.args.get("tab", "")
    return tab if (tab in {"compose", "finish", "vote"}) else "compose"


async def _write_as_committee_member(
    write: storage.Write, session: web.Committer, project_key: safe.ProjectKey
) -> storage.WriteAsCommitteeMember:
    if session.is_admin:
        return await write.as_project_committee_admin(project_key)
    return await write.as_project_committee_member(project_key)


async def _write_as_release_manager(
    write: storage.Write, session: web.Committer, project_key: safe.ProjectKey
) -> storage.WriteAsReleaseManager:
    if session.is_admin:
        return await write.as_project_committee_admin(project_key)
    return await write.as_project_release_manager(project_key)


_VIEW_HANDLERS: Final[dict[type, Callable[[web.Committer, Any], Awaitable[web.WerkzeugResponse]]]] = {
    shared.projects.AddCategoryForm: _process_add_category,
    shared.projects.AddExpectedDistributionsForm: _process_add_expected_distributions,
    shared.projects.AddExpectedPurlsForm: _process_add_expected_purls,
    shared.projects.AddLanguageForm: _process_add_language,
    shared.projects.ClearCycleOverrideForm: _process_clear_cycle_override,
    shared.projects.ComposePolicyForm: _process_compose_form,
    shared.projects.EditCycleDatesForm: _process_edit_cycle_dates_form,
    shared.projects.EditMetadataForm: _process_edit_metadata_form,
    shared.projects.EditVersionSchemeForm: _process_edit_version_scheme_form,
    shared.projects.FinishPolicyForm: _process_finish_form,
    shared.projects.MoveCycleOverridesForm: _process_move_cycle_overrides,
    shared.projects.SecurityForm: _process_security_form,
    shared.projects.SeedExpectedDistributionsForm: _process_seed_expected_distributions,
    shared.projects.RemoveCategoryForm: _process_remove_category,
    shared.projects.RemoveCycleOverridesForm: _process_remove_cycle_overrides,
    shared.projects.RemoveExpectedDistributionForm: _process_remove_expected_distribution,
    shared.projects.RemoveLanguageForm: _process_remove_language,
    shared.projects.VotePolicyForm: _process_vote_form,
}
