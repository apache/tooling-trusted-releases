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


from typing import Literal

import htpy
import quart

import atr.blueprints.get as get
import atr.config as config
import atr.construct as construct
import atr.db as db
import atr.db.interaction as interaction
import atr.errors as errors
import atr.form as form
import atr.get.compose as compose
import atr.get.projects as projects
import atr.htm as htm
import atr.models.safe as safe
import atr.models.sql as sql
import atr.post as post
import atr.render as render
import atr.sessions as sessions
import atr.shared as shared
import atr.storage as storage
import atr.strings as strings
import atr.template as template
import atr.user as user
import atr.util as util
import atr.web as web


@get.typed
async def selected(
    session: web.Committer,
    _voting: Literal["voting"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> web.WerkzeugResponse | str:
    """
    URL: /voting/<project_key>/<version_key>
    """
    await session.prevent_confusing_ui_display(project_key)
    async with db.session() as data:
        match await interaction.release_ready_to_start_vote(session, project_key, version_key, data):
            case str() as error:
                return await session.redirect(
                    compose.selected,
                    error=error,
                    project_key=str(project_key),
                    version_key=str(version_key),
                )
            case (release, committee):
                pass

        permitted_recipients = util.permitted_podling_first_round_recipients(
            session.uid,
            committee.list_domain,
            is_podling=committee.is_podling,
            settings=await interaction.release_settings(release),
            dev_lists=await interaction.committee_dev_lists(committee),
        )
        second_round_recipients = (
            util.permitted_podling_second_round_recipients(session.uid) if committee.is_podling else []
        )

        settings = await interaction.release_settings(release, data)
        min_hours = settings.policy_min_hours
        if (min_hours == 0) and config.is_production_mode():
            min_hours = 72

        vote_mode = release.effective_vote_mode
        default_subject_template = await construct.start_vote_subject_default(project_key, version_key)
        template_warning = None
        if release.expedited:
            default_body_template = construct.START_VOTE_EXPEDITED_DEFAULT
        else:
            resolved_template = await construct.resolve_template(release, "start_vote")
            default_body_template = resolved_template.body
            template_warning = resolved_template.warning
        subject_template_hash = construct.template_hash(default_subject_template)

        options = construct.StartVoteOptions(
            asfuid=session.uid,
            fullname=session.fullname,
            project_key=project_key,
            version_key=release.safe_version_key,
            revision_number=release.safe_latest_revision_number,
            vote_duration=(0 if release.expedited else min_hours),
            release_notes=construct.RELEASE_NOTES_VARIABLE,
        )
        # Someone reads this email before it is sent, so the page says which variables have no value
        missing: list[str] = []
        default_subject, default_body = await construct.start_vote_subject_and_body(
            default_subject_template, default_body_template, options, missing
        )
        if missing:
            template_warning = " ".join(filter(None, [template_warning, construct.no_value_warning(missing)]))

        async with storage.read(session) as read:
            concern_groups = await shared.voting.concern_groups_for_release(read.as_general_public(), release)
        flash_data = await sessions.form_error_pop(quart.request.path)
        submitted_concerns = util.submitted_concerns_from_flash(flash_data)

        publish_eligible = user.is_committee_member(committee, session.uid)
        default_download_path_suffix = await _default_download_path_suffix(release)
        content = await _render_page(
            release=release,
            revision_number=str(release.safe_latest_revision_number),
            permitted_recipients=permitted_recipients,
            second_round_recipients=second_round_recipients,
            podling_vote_round=_podling_vote_round(release, committee),
            default_subject=default_subject,
            subject_template_hash=subject_template_hash,
            default_body=default_body,
            template_warning=template_warning,
            min_hours=min_hours,
            vote_mode=vote_mode,
            automatic_vote_resolution=committee.effective_automatic_vote_resolution,
            asf_uid=session.uid,
            concern_groups=concern_groups,
            submitted_concerns=submitted_concerns,
            flash_data=flash_data,
            publish_eligible=publish_eligible,
            default_download_path_suffix=default_download_path_suffix,
            expedited=release.expedited,
        )

        return await template.blank(
            title=f"Start voting on {release.project.short_display_name} {release.version}",
            content=content,
            javascripts=["vote-body-duration", "cc-bcc-exclusive", "publish-location-preview"],
        )


def _add_automatic_publish_fields(
    custom: dict[str, htm.Element | htm.VoidElement],
    skip: list[str],
    publish_eligible: bool,
) -> None:
    if not publish_eligible:
        skip.append("automatic_publish_when_resolved")
        skip.append("download_path_suffix")
        return
    custom["automatic_publish_when_resolved"] = htm.div[
        htpy.input(
            type="checkbox",
            name="automatic_publish_when_resolved",
            id="automatic_publish_when_resolved",
            value="on",
            checked=True,
            class_="form-check-input",
        ),
        htm.div(".form-text.text-muted.mt-1")[
            "If enabled, ATR will publish the approved revision to SVN automatically",
            " when the final approving vote resolves.",
        ],
    ]


async def _default_download_path_suffix(release: sql.Release) -> safe.RelPath | None:
    return await construct.effective_download_path_suffix(release)


def _podling_vote_round(release: sql.Release, committee: sql.Committee) -> int | None:
    if not committee.is_podling:
        return None
    return 2 if (release.podling_thread_id is not None) else 1


def _render_body_field(body: str, project_key: str) -> htm.Element:
    """Render the body textarea with a link to edit the template."""
    textarea = htpy.textarea(
        "#body.form-control.font-monospace",
        name="body",
        rows="12",
    )[body]

    settings_url = util.as_url(projects.view, project_key=project_key) + "?tab=vote#start_vote_template"
    link = htm.div(".form-text.text-muted.mt-2")[
        "To edit the template, go to the ",
        htm.a(href=settings_url)["project settings"],
        ".",
    ]

    return htm.div[textarea, link]


async def _render_page(  # noqa: C901
    release,
    revision_number: str,
    permitted_recipients: list[str],
    second_round_recipients: list[str],
    podling_vote_round: int | None,
    default_subject: str,
    subject_template_hash: str,
    default_body: str,
    template_warning: str | None,
    min_hours: int,
    vote_mode: sql.VoteMode,
    automatic_vote_resolution: bool,
    asf_uid: str,
    concern_groups: list[util.ConcernGroup],
    submitted_concerns: list[str],
    flash_data: dict,
    publish_eligible: bool,
    default_download_path_suffix: safe.RelPath | None,
    expedited: bool,
) -> htm.Element:
    page = htm.Block()

    back_link_url = util.as_url(
        compose.selected,
        project_key=release.project.key,
        version_key=release.version,
    )
    render.html_nav(
        page,
        back_link_url,
        f"Compose {release.short_display_name}",
        "COMPOSE",
    )

    page.h1(".mb-4")[
        "Start voting on ",
        htm.strong[release.project.short_display_name],
        " ",
        htm.em[release.version],
    ]

    if banner := render.archived_project_banner(release.project, errors.RELEASE_ACTIONS_DISABLED):
        page.append(banner)

    page.div(".px-3.py-4.mb-4.bg-light.border.rounded")[
        htm.p(".mb-0")[
            "Starting a vote for this draft release will cause an email to be sent to the appropriate mailing list, "
            "and advance the draft to the VOTE phase."
        ]
    ]

    if template_warning is not None:
        page.div(".alert.alert-warning.mb-4", role="alert")[template_warning]

    if (vote_mode == sql.VoteMode.TRUSTED) and (not expedited) and (podling_vote_round is None):
        rule = (
            strings.AUTOMATIC_VOTE_RESOLUTION_RULE if automatic_vote_resolution else strings.MANUAL_VOTE_RESOLUTION_RULE
        )
        page.div(".p-3.mb-4.bg-info-subtle.border.border-info.rounded")[htm.strong["Streamlined voting. "], rule]

    if expedited:
        private_address = f"private@{release.committee.list_domain}"
        page.div(".p-3.mb-4.bg-info-subtle.border.border-info.rounded")[
            htm.strong["Expedited release. "],
            "People vote on the ATR website, and ballots and the announcement are sent only to ",
            htm.code[private_address],
            ". There is no minimum duration, and a PMC member must resolve the vote manually.",
        ]

    cancel_url = util.as_url(
        compose.selected,
        project_key=release.project.key,
        version_key=release.version,
    )

    custom_subject_widget = _render_subject_field(default_subject, release.project.key)
    custom: dict[str, htm.Element | htm.VoidElement] = {"subject": custom_subject_widget}
    body = _submitted_body(flash_data, default_body)

    if expedited:
        private_address = f"private@{release.committee.list_domain}"
        custom["email_to"] = htm.div[
            htpy.input(type="hidden", name="email_to", value=private_address),
            htm.div(".form-control.bg-light.font-monospace")[private_address],
            htm.div(".form-text.text-muted.mt-2")[
                "Ballots and the vote announcement are sent only to this private list.",
            ],
        ]
        custom["body"] = htm.div[
            htpy.textarea(
                "#body.form-control.font-monospace",
                name="body",
                rows="12",
            )[body],
            htm.div(".form-text.text-muted.mt-2")[
                "This is the default expedited vote message. Edit it if needed before sending.",
            ],
        ]
        skip = [
            "email_cc",
            "email_bcc",
            "second_round_email_to",
            "vote_duration",
            "notify_when_finished",
            "automatic_publish_when_resolved",
            "download_path_suffix",
        ]
        if concern_groups:
            custom["concerns_noted"] = render.html_concerns_noted_checkboxes(concern_groups, checked=submitted_concerns)
        else:
            skip.append("concerns_noted")
    else:
        documentation = None
        if config.get().ATR_STATUS == "ALPHA":
            documentation = (
                "Note: The options to send to the user-tests "
                "mailing list and yourself are provided for "
                "testing purposes only, and will not be "
                "available in the finished version of ATR. "
                "If the option you pick is not a mailing list, "
                "you will not be able to use vote tabulation."
            )
        custom["body"] = _render_body_field(body, release.project.key)
        settings = await interaction.release_settings(release)
        policy_to, policy_cc, policy_bcc = settings.policy_recipients(sql.RecipientAction.VOTE)
        permitted_set = set(permitted_recipients)
        fallback_to = permitted_recipients[0] if permitted_recipients else None
        default_to = policy_to if (policy_to in permitted_set) else fallback_to
        settings_url = util.as_url(projects.view, project_key=release.project.key) + "?tab=vote#email_to"
        custom["email_to"] = htm.div[
            render.html_recipients_to_radios(
                permitted_recipients,
                default_to=default_to,
                documentation=documentation,
            ),
            htpy.details(".mt-2")[
                htpy.summary["Select CC and BCC recipients"],
                render.html_recipients_cc_bcc_table(
                    permitted_recipients,
                    selected_cc={address for address in policy_cc if (address in permitted_set)},
                    selected_bcc={address for address in policy_bcc if (address in permitted_set)},
                ),
            ],
            render.html_recipients_defaults_note(settings_url),
        ]
        skip = ["email_cc", "email_bcc"]

        if concern_groups:
            custom["concerns_noted"] = render.html_concerns_noted_checkboxes(concern_groups, checked=submitted_concerns)
        else:
            skip.append("concerns_noted")

        if second_round_recipients:
            default_second_round = second_round_recipients[0]
            custom["second_round_email_to"] = htm.div[
                render.html_recipients_to_radios(
                    second_round_recipients,
                    default_to=default_second_round,
                    field_name="second_round_email_to",
                ),
            ]
        else:
            skip.append("second_round_email_to")

        if (vote_mode == sql.VoteMode.TRUSTED) and (not automatic_vote_resolution):
            skip.extend(["notify_when_finished", "automatic_publish_when_resolved", "download_path_suffix"])
        elif vote_mode == sql.VoteMode.TRUSTED:
            if podling_vote_round == 1:
                vote_label = "first round vote"
            elif podling_vote_round == 2:
                vote_label = "second round vote"
            else:
                vote_label = "vote"
            custom["notify_when_finished"] = htm.div[
                htpy.input(
                    type="checkbox",
                    name="notify_when_finished",
                    id="notify_when_finished",
                    value="on",
                    class_="form-check-input",
                ),
                htm.div(".form-text.text-muted.mt-1")[
                    f"If enabled, ATR will email {asf_uid}@apache.org when it resolves the {vote_label} itself. "
                    f"It always emails you if the {vote_label} ends and you need to resolve it.",
                ],
            ]
            skip.append("automatic_publish_when_resolved")
        else:
            skip.append("notify_when_finished")
            _add_automatic_publish_fields(custom, skip, publish_eligible)

    # Not the submitted body, as the box would go if the variable was removed from it
    if construct.RELEASE_NOTES_VARIABLE not in default_body:
        skip.append("release_notes")

    download_suffix_default = str(default_download_path_suffix) if (default_download_path_suffix is not None) else ""
    publish_location, publish_mismatch = await construct.publish_location_for_release(
        release, default_download_path_suffix
    )
    vote_form = await form.render(
        model_cls=shared.voting.StartVotingForm,
        submit_label="Send vote email",
        cancel_url=cancel_url,
        defaults={
            "vote_duration": min_hours,
            "vote_mode": vote_mode,
            "vote_resolution": "automatic" if automatic_vote_resolution else "manual",
            "subject_template_hash": subject_template_hash,
            "body": default_body,
            "rendered_revision": revision_number,
            "download_path_suffix": download_suffix_default,
        },
        custom=custom,
        notes={
            "download_path_suffix": render.publish_location_note_for_release(
                release, download_suffix_default, publish_location, publish_mismatch
            )
        },
        prefixes={"download_path_suffix": construct.publish_location_directory(release.committee)},
        skip=skip,
        flash_error_data=flash_data,
    )
    page.append(vote_form)

    preview_url = util.as_url(
        post.voting.body_preview,
        project_key=release.project.key,
        version_key=release.version,
    )
    page.append(htpy.div("#vote-body-config.d-none", data_preview_url=preview_url, data_pristine_body=default_body))

    return page.collect()


def _render_subject_field(default_subject: str, project_key: str) -> htm.Element:
    settings_url = util.as_url(projects.view, project_key=project_key) + "#start_vote_subject"
    return htm.div[
        htpy.input(
            type="text",
            name="subject",
            id="subject",
            value=default_subject,
            readonly=True,
            **{"class": "form-control bg-light"},
        ),
        htm.div(".form-text.text-muted.mt-2")[
            "The subject is computed from the template when the email is sent. ",
            "To edit the template, go to the ",
            htm.a(href=settings_url)["project settings"],
            ".",
        ],
    ]


def _submitted_body(flash_data: dict, default_body: str) -> str:
    """The email as it was when the form was refused, or the default if it wasn't."""
    entry = flash_data.get("body") or flash_data.get("!body") or {}
    original = entry.get("original")
    return original if isinstance(original, str) else default_body
