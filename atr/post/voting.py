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

from typing import Literal

import atr.blueprints.post as post
import atr.construct as construct
import atr.db as db
import atr.db.interaction as interaction
import atr.form as form
import atr.get as get
import atr.log as log
import atr.models.safe as safe
import atr.models.sql as sql
import atr.shared as shared
import atr.storage as storage
import atr.user as user
import atr.util as util
import atr.web as web


class BodyPreviewForm(form.Form):
    vote_duration: form.Int = form.label("Vote duration")
    vote_mode: sql.VoteMode = form.label("Vote mode", widget=form.Widget.HIDDEN)
    rendered_revision: safe.RevisionNumber = form.label("Rendered revision", widget=form.Widget.HIDDEN)


@post.typed
async def body_preview(
    session: web.Committer,
    _voting_body_preview: Literal["voting/body/preview"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    preview_form: BodyPreviewForm,
) -> web.QuartResponse:
    """
    URL: /voting/body/preview/<project_key>/<version_key>
    """

    async with db.session() as data:
        release = await session.release(
            project_key,
            version_key,
            data=data,
            with_release_policy=True,
            with_project_release_policy=True,
        )
        vote_mode = release.effective_vote_mode
    if vote_mode != preview_form.vote_mode:
        return web.TextResponse(
            "The vote mode has changed since you loaded the form. Please reload and try again.", 409
        )

    default_subject_template = await construct.start_vote_subject_default(project_key, version_key)
    default_body_template = (await construct.resolve_template(release, "start_vote")).body

    options = construct.StartVoteOptions(
        asfuid=session.uid,
        fullname=session.fullname,
        project_key=project_key,
        version_key=version_key,
        revision_number=preview_form.rendered_revision,
        vote_duration=preview_form.vote_duration,
        release_notes=construct.RELEASE_NOTES_VARIABLE,
    )
    # The page that asks for this preview says which variables have no value
    _, body = await construct.start_vote_subject_and_body(default_subject_template, default_body_template, options, [])

    return web.TextResponse(body)


@post.typed
async def selected(  # noqa: C901
    session: web.Committer,
    _voting: Literal["voting"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    start_voting_form: shared.voting.StartVotingForm,
) -> web.WerkzeugResponse | str:
    """
    URL: /voting/<project_key>/<version_key>
    """

    async with db.session() as data:
        match await interaction.release_ready_to_start_vote(session, project_key, version_key, data):
            case str() as error:
                return await session.redirect(
                    get.compose.selected,
                    error=error,
                    project_key=str(project_key),
                    version_key=str(version_key),
                )
            case (release, committee):
                pass

        if start_voting_form.rendered_revision != release.safe_latest_revision_number:
            return await session.redirect(
                get.voting.selected,
                error="A newer revision appeared. Please reload and review the vote before starting it.",
                project_key=str(project_key),
                version_key=str(version_key),
            )

        vote_mode = release.effective_vote_mode
        if vote_mode != start_voting_form.vote_mode:
            return await session.form_error(
                "vote_mode",
                "The vote mode has changed since you loaded the form. Please reload and try again.",
            )

        second_round_template = ""
        if committee.is_podling and (release.podling_thread_id is None):
            second_round_template = (await construct.resolve_template(release, "start_vote")).body
        try:
            body = construct.vote_body_with_release_notes(
                start_voting_form.body, start_voting_form.release_notes, second_round_template
            )
        except ValueError as e:
            return await session.form_error("release_notes", str(e))

        if release.expedited:
            return await _start_expedited(
                session, release, committee, start_voting_form, project_key, version_key, body
            )

        notify_error = await _notify_opt_in_error(session, start_voting_form, vote_mode)
        if notify_error is not None:
            return notify_error

        publish_error = await _publish_opt_in_error(session, start_voting_form, committee)
        if publish_error is not None:
            return publish_error

        permitted_recipients = util.permitted_podling_first_round_recipients(
            session.uid,
            committee.list_domain,
            is_podling=committee.is_podling,
            settings=await interaction.release_settings(release),
            dev_lists=await interaction.committee_dev_lists(committee),
        )
        all_addrs = [start_voting_form.email_to, *start_voting_form.email_cc, *start_voting_form.email_bcc]
        for addr in all_addrs:
            if addr not in permitted_recipients:
                return await session.form_error(
                    "email_to",
                    f"Invalid recipient selection: {addr}",
                )

        second_round_email_to: str | None = None
        if committee.is_podling and (start_voting_form.second_round_email_to is not None):
            second_round_permitted = util.permitted_podling_second_round_recipients(session.uid)
            if start_voting_form.second_round_email_to not in second_round_permitted:
                return await session.form_error(
                    "second_round_email_to",
                    f"Invalid second round recipient selection: {start_voting_form.second_round_email_to}",
                )
            second_round_email_to = start_voting_form.second_round_email_to

        subject_template = await construct.start_vote_subject_default(project_key, version_key)
        current_hash = construct.template_hash(subject_template)
        if current_hash != start_voting_form.subject_template_hash:
            return await session.form_error(
                "subject_template_hash",
                "The subject template has been modified since you loaded the form. Please reload and try again.",
            )

        async with storage.read(session) as read:
            concern_groups = await shared.voting.concern_groups_for_release(read.as_general_public(), release)
        missing = util.missing_concern_groups(concern_groups, start_voting_form.concerns_noted)
        if missing:
            return await session.form_error(
                "concerns_noted",
                util.concern_acknowledgement_error(missing),
            )

        # Substitute the subject template (must be done here, not in task, as it requires app context)
        options = construct.StartVoteOptions(
            asfuid=session.uid,
            fullname=session.fullname,
            project_key=project_key,
            version_key=version_key,
            revision_number=release.safe_latest_revision_number,
            vote_duration=start_voting_form.vote_duration,
        )
        # The page that this form is on has said which variables have no value
        subject, _ = await construct.start_vote_subject_and_body(subject_template, "", options, [])

        try:
            async with storage.write_as_project_release_manager(project_key) as warm:
                _task = await warm.vote.start(
                    start_voting_form.email_to,
                    project_key,
                    version_key,
                    start_voting_form.vote_duration,
                    subject,
                    body,
                    session.fullname,
                    promote=True,
                    permitted_recipients=permitted_recipients,
                    email_cc=start_voting_form.email_cc,
                    email_bcc=start_voting_form.email_bcc,
                    second_round_email_to=second_round_email_to,
                    expected_vote_mode=start_voting_form.vote_mode,
                    expected_automatic_vote_resolution=(start_voting_form.vote_resolution == "automatic"),
                    expected_revision=start_voting_form.rendered_revision,
                    notify_when_finished=start_voting_form.notify_when_finished,
                    automatic_publish_when_resolved=start_voting_form.automatic_publish_when_resolved,
                    download_path_suffix=start_voting_form.download_path_suffix,
                    acknowledged_concerns=frozenset(start_voting_form.concerns_noted),
                    release_notes=start_voting_form.release_notes,
                )
        except storage.AccessError as e:
            if e.status != 409:
                raise
            return await session.redirect(
                get.voting.selected,
                error=str(e),
                project_key=str(project_key),
                version_key=str(version_key),
            )

        log.info(f"Vote email will be sent to: {all_addrs}")
        return await session.redirect(
            get.vote.selected,
            success=f"The vote announcement email will soon be sent to {start_voting_form.email_to}.",
            project_key=str(project_key),
            version_key=str(version_key),
        )


async def _notify_opt_in_error(
    session: web.Committer,
    start_voting_form: shared.voting.StartVotingForm,
    vote_mode: sql.VoteMode,
) -> web.WerkzeugResponse | None:
    if start_voting_form.notify_when_finished and (vote_mode != sql.VoteMode.TRUSTED):
        return await session.form_error(
            "notify_when_finished",
            "Vote end reminders are only available with streamlined voting.",
        )
    return None


async def _publish_opt_in_error(
    session: web.Committer,
    start_voting_form: shared.voting.StartVotingForm,
    committee: sql.Committee,
) -> web.WerkzeugResponse | None:
    if not start_voting_form.automatic_publish_when_resolved:
        return None
    if not user.is_committee_member(committee, session.uid):
        return await session.form_error(
            "automatic_publish_when_resolved",
            "Automatic SVN publish requires a committee member initiator.",
        )
    return None


async def _start_expedited(
    session: web.Committer,
    release: sql.Release,
    committee: sql.Committee,
    start_voting_form: shared.voting.StartVotingForm,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    body: str,
) -> web.WerkzeugResponse | str:
    subject_template = await construct.start_vote_subject_default(project_key, version_key)
    if construct.template_hash(subject_template) != start_voting_form.subject_template_hash:
        return await session.form_error(
            "subject_template_hash",
            "The subject template has been modified since you loaded the form. Please reload and try again.",
        )

    async with storage.read(session) as read:
        concern_groups = await shared.voting.concern_groups_for_release(read.as_general_public(), release)
    missing = util.missing_concern_groups(concern_groups, start_voting_form.concerns_noted)
    if missing:
        return await session.form_error("concerns_noted", util.concern_acknowledgement_error(missing))

    options = construct.StartVoteOptions(
        asfuid=session.uid,
        fullname=session.fullname,
        project_key=project_key,
        version_key=version_key,
        revision_number=release.safe_latest_revision_number,
        vote_duration=0,
    )
    # The page that this form is on has said which variables have no value
    subject, _ = await construct.start_vote_subject_and_body(subject_template, "", options, [])

    try:
        async with storage.write_as_project_release_manager(project_key) as warm:
            await warm.vote.start(
                start_voting_form.email_to,
                project_key,
                version_key,
                0,
                subject,
                body,
                session.fullname,
                promote=True,
                expected_vote_mode=sql.VoteMode.TRUSTED,
                expected_revision=start_voting_form.rendered_revision,
                acknowledged_concerns=frozenset(start_voting_form.concerns_noted),
                release_notes=start_voting_form.release_notes,
            )
    except storage.AccessError as e:
        if e.status != 409:
            raise
        return await session.redirect(
            get.voting.selected,
            error=str(e),
            project_key=str(project_key),
            version_key=str(version_key),
        )

    private_address = f"private@{committee.list_domain}"
    return await session.redirect(
        get.vote.selected,
        success=f"The expedited vote announcement will soon be sent to {private_address}.",
        project_key=str(project_key),
        version_key=str(version_key),
    )
