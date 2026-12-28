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
import urllib.parse
from typing import Literal

import htpy

import atr.blueprints.get as get
import atr.constants as constants
import atr.construct as construct
import atr.cycles as cycles
import atr.db.interaction as interaction
import atr.form
import atr.get.projects as projects
import atr.htm as htm
import atr.log as log
import atr.models as models
import atr.models.safe as safe
import atr.models.sql as sql
import atr.post as post
import atr.registry as registry
import atr.render as render
import atr.shared as shared
import atr.source as source
import atr.storage as storage
import atr.strings as strings
import atr.tabulate as tabulate
import atr.template as template
import atr.user as user
import atr.util as util
import atr.web as web


@dataclasses.dataclass(frozen=True)
class EmailContextRow:
    asf_uid_or_email: str
    link_url: str
    name: str
    outside_thread: bool
    quotation: str
    status_label: str
    vote: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class TrustedBallotRow:
    cast_at: str
    choice: str
    is_binding: bool
    receipt_message_id: str
    receipt_url: str | None
    status_label: str
    voter_asf_uid: str
    voter_fullname: str


@dataclasses.dataclass(frozen=True)
class VoteCountRow:
    abstain: int
    label: str
    no: int
    total: int
    yes: int


def format_utc(timestamp: datetime.datetime) -> str:
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=datetime.UTC)
    else:
        timestamp = timestamp.astimezone(datetime.UTC)
    return timestamp.strftime("%Y-%m-%d %H:%M UTC")


@get.typed
async def selected(  # noqa: C901
    session: web.Committer,
    _resolve: Literal["resolve"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> str:
    """
    URL: /resolve/<project_key>/<version_key>
    """
    asf_uid = session.uid
    full_name = session.fullname

    release = await session.release(
        project_key,
        version_key,
        phase=sql.ReleasePhase.RELEASE_CANDIDATE,
        with_release_policy=True,
        with_project_release_policy=True,
    )
    details = None
    committee = None
    thread_id = None
    archive_url = None
    fetch_error = None

    latest_vote_task = await interaction.release_current_vote_task(release)
    if (latest_vote_task is not None) and (not release.expedited):
        task_mid = interaction.task_mid_get(latest_vote_task)
        task_recipient = interaction.task_recipient_get(latest_vote_task)
        if task_mid:
            async with storage.write(session) as write:
                wagp = write.as_general_public()
                try:
                    archive_url = await wagp.cache.get_message_archive_url(task_mid, task_recipient, strict=True)
                except util.FetchError as e:
                    log.warning(f"Vote thread lookup unavailable for {project_key}/{version_key}: {e}")
                    fetch_error = _archive_lookup_error()

    if archive_url:
        thread_id = archive_url.split("/")[-1]
        if thread_id:
            try:
                committee = await tabulate.vote_committee(thread_id, release)
                excluded_message_ids = None
                if (release.effective_vote_mode == sql.VoteMode.TRUSTED) and (release.current_vote_seq is not None):
                    excluded_message_ids = await interaction.ballot_receipt_message_ids(
                        release.key, release.current_vote_seq
                    )
                details = await tabulate.vote_details(
                    committee, thread_id, release, excluded_message_ids=excluded_message_ids
                )
            except (util.FetchError, ValueError) as e:
                log.warning(f"Automatic vote tabulation unavailable for {project_key}/{version_key}: {e}")
                fetch_error = _tabulation_error(e)
        else:
            fetch_error = "The vote thread could not yet be found."
    elif (fetch_error is None) and (not release.expedited):
        fetch_error = "The vote thread could not yet be found."

    mail_warnings: list[str] = []
    vote_task_error = None
    if (latest_vote_task is not None) and (latest_vote_task.status == sql.TaskStatus.FAILED):
        vote_task_error = latest_vote_task.error or "unknown error"
    elif (latest_vote_task is not None) and isinstance(latest_vote_task.result, models.results.VoteInitiate):
        mail_warnings = latest_vote_task.result.mail_send_warnings

    pass_fail_allowed = interaction.vote_pass_fail_allowed(latest_vote_task)
    is_security_team = constants.SECURITY_COMMITTEE_KEY in session.member_committees
    bypass_active = interaction.vote_resolution_bypass(release, session.uid) or is_security_team
    vote_end = interaction.vote_end_get(latest_vote_task)
    is_trusted_mode = release.effective_vote_mode == sql.VoteMode.TRUSTED
    vote_round = interaction.trusted_vote_round(release)
    binding_label, non_binding_label = user.binding_terminology(vote_round)
    binding_label_inline = user.binding_label_inline(binding_label)
    vote_seq = release.current_vote_seq
    trusted_ballot_rows: list[TrustedBallotRow] = []
    trusted_has_vote_serial = vote_seq is not None
    trusted_outcome = ""
    trusted_summary = None
    trusted_passed = False
    vote_recipient = interaction.task_recipient_get(latest_vote_task) if (latest_vote_task is not None) else None
    if is_trusted_mode and (vote_seq is not None):
        ballots = await interaction.ballots_for_resolution(release.key, vote_seq)
        trusted_ballot_details, trusted_summary = await interaction.trusted_ballot_details_from_ballots(
            release,
            ballots,
            vote_round,
        )
        trusted_ballot_rows = _trusted_ballot_rows(trusted_ballot_details, vote_recipient, expedited=release.expedited)
        trusted_passed = tabulate.binding_vote_passes(
            trusted_summary.binding_votes_yes, trusted_summary.binding_votes_no
        )
    email_context_votes = _email_context_rows(details.votes) if (details is not None) else []
    email_context_summary = _email_context_summary_rows(details.votes) if (details is not None) else []
    identifications = {
        identification.asf_eid: identification for identification in await interaction.vote_identifications(release.key)
    }
    interpretations = await interaction.vote_interpretations(release.key)
    interpreted_by = {interpretation.asf_eid: interpretation.asf_uid for interpretation in interpretations}
    unlinked_addresses = (details is not None) and any(
        (vote.asf_uid_or_email == vote.from_email) for vote in details.votes.values()
    )

    defaults: dict[str, object] = {
        "vote_mode": release.effective_vote_mode,
        "vote_seq": vote_seq,
    }
    if release.podling_thread_id:
        committee_name = "Incubator"
    elif release.committee is not None:
        committee_name = release.committee.display_name
    elif committee is not None:
        committee_name = committee.display_name
    else:
        committee_name = release.project.key

    # ATR_TALLY is final here - tabulation has been attempted. OUTCOME stays as
    # the variable since the user picks via the form; POST substitutes it
    atr_tally = ""
    outcome = "{{OUTCOME}}"
    if trusted_summary is not None:
        atr_tally = tabulate.trusted_tally_block(
            trusted_summary,
            binding_label,
            non_binding_label,
            thread_id=thread_id,
            podling_thread_id=release.podling_thread_id,
        )
    elif (not is_trusted_mode) and (details is not None) and (thread_id is not None):
        atr_tally = tabulate.email_tally_block(
            details.votes,
            details.summary,
            thread_id,
            binding_label,
            non_binding_label,
            podling_thread_id=release.podling_thread_id,
            binding_member_label=user.binding_member_label(vote_round),
        )
        defaults["vote_result"] = "Passed" if details.passed else "Failed"

    resolved_template = await construct.resolve_template(release, "finish_vote")
    email_body = construct.finish_vote_body(
        resolved_template.body,
        {
            "ATR_TALLY": atr_tally,
            "COMMITTEE": committee_name,
            "CYCLE": cycles.cycle_text(release.project, release.version),
            "MAJOR_VERSION": construct.major_version(release.version),
            "OUTCOME": outcome,
            "PROJECT_NAME": release.project.short_display_name,
            "VERSION": release.version,
            "YOUR_ASF_ID": asf_uid,
            "YOUR_FULL_NAME": full_name,
        },
    )
    defaults["email_body"] = email_body

    if is_trusted_mode:
        binding_sufficient = trusted_passed
    else:
        binding_sufficient = (details is not None) and tabulate.binding_vote_passes(
            details.summary["binding_votes_yes"], details.summary["binding_votes_no"]
        )

    if trusted_summary is not None:
        trusted_outcome = _trusted_outcome(trusted_summary, binding_label_inline)

    cancel_only = False
    submit_classes = "btn-primary"
    submit_label = strings.RESOLVE_VOTE_BUTTON
    duration_blocks_result = (not pass_fail_allowed) and (not bypass_active)
    early_completion = (
        duration_blocks_result
        and binding_sufficient
        and (vote_end is not None)
        and (release.committee is not None)
        and (
            await user.is_binding_for_release(release.committee, asf_uid, vote_round, project_key=release.project_key)
        )[0]
    )
    if early_completion:
        form_cls = shared.resolve.SubmitForm
        defaults["vote_result"] = [("Passed", "Passed"), ("Cancelled", "Cancelled")]
    elif duration_blocks_result:
        cancel_only = True
        defaults["email_body"] = email_body.replace("{{OUTCOME}}", "was cancelled")
        defaults["vote_result"] = "Cancelled"
        form_cls = shared.resolve.CancelSubmitForm
        submit_classes = "btn-danger"
        submit_label = "Cancel vote"
    elif is_trusted_mode:
        form_cls = shared.resolve.SubmitForm
        vote_result_choices = [("Failed", "Failed"), ("Cancelled", "Cancelled")]
        if binding_sufficient or bypass_active:
            vote_result_choices.insert(0, ("Passed", "Passed"))
        defaults["vote_result"] = vote_result_choices
    else:
        form_cls = shared.resolve.SubmitForm

    is_podling_first_round = (
        (release.committee is not None) and release.committee.is_podling and (release.podling_thread_id is None)
    )
    second_round_startable = (
        is_podling_first_round
        and (not is_trusted_mode)
        and (release.current_vote_seq is not None)
        and (archive_url is not None)
        and (await interaction.release_early_second_round_task(release) is None)
    )
    custom: dict[str, htm.Element | htm.VoidElement] = {}
    skip: list[str] = []
    if (form_cls is shared.resolve.SubmitForm) and is_trusted_mode and is_podling_first_round:
        defaults["automatic_resolve_when_finished"] = True
        custom["automatic_resolve_when_finished"] = htm.div[
            htpy.input(
                type="checkbox",
                name="automatic_resolve_when_finished",
                id="automatic_resolve_when_finished",
                value="on",
                checked=True,
                class_="form-check-input",
            ),
            htm.div(".form-text.text-muted.mt-1")[
                "If enabled, ATR will resolve the second round vote automatically, "
                "using only ATR ballots, when its voting period ends.",
            ],
        ]
        custom["notify_when_finished"] = htm.div[
            htpy.input(
                type="checkbox",
                name="notify_when_finished",
                id="notify_when_finished",
                value="on",
                class_="form-check-input",
            ),
            htm.div(".form-text.text-muted.mt-1")[
                f"If enabled, ATR will send an email to {session.uid}@apache.org when the second round vote finishes.",
            ],
        ]
    else:
        skip.append("automatic_resolve_when_finished")
        skip.append("notify_when_finished")

    # Show the To for reference and offer a grid
    # to add further cc/bcc with inherited recipients locked.
    defaults["result_email_to"] = vote_recipient or "the original vote thread recipients"
    if release.expedited:
        custom["email_cc"] = htm.div(".form-text.text-muted")[
            "This is an expedited release, so the result is sent only to the private list"
            " and additional recipients cannot be added.",
        ]
    else:
        custom["email_cc"] = await _result_recipients_grid(release, session.uid, vote_recipient, latest_vote_task)
    skip.append("email_bcc")
    if (not early_completion) or (release.project_key in registry.TOOLING_PRESIDENTS_COMMITTEE_PROJECTS):
        skip.append("early_reason")
    if not is_security_team:
        skip.append("security_override")

    # A cancel-only form already knows the result, so its subject has it filled in
    subject_template = (await interaction.release_settings(release)).policy_finish_vote_subject
    defaults["result_subject"] = construct.finish_vote_subject(
        subject_template, release.project, release.version, "cancelled" if cancel_only else ""
    )

    pre_submit: htm.Element | None = None
    if (not binding_sufficient) and (pass_fail_allowed or bypass_active):
        icon = htpy.i(class_="bi bi-exclamation-triangle me-1")
        if is_trusted_mode:
            message = (
                f"The ATR ballot record does not contain sufficient {binding_label_inline} +1 votes to"
                f" pass (at least 3 {binding_label_inline} +1 votes are required, with more +1 than -1)."
            )
        elif details is not None:
            interpreted = any((vote.asf_eid in interpreted_by) for vote in details.votes.values())
            tabulation = "automated and interpreted" if interpreted else "automated"
            message = (
                f"The {tabulation} tabulation did not find sufficient {binding_label_inline} +1 votes to"
                f" pass (at least 3 {binding_label_inline} +1 votes are required, with more +1 than -1)."
                " Note that the tabulation is heuristic and may not have parsed all votes"
                " correctly."
            )
        else:
            message = (
                f"The vote thread could not be tabulated, so {binding_label_inline} vote requirements"
                " could not be verified automatically."
            )
        if bypass_active and is_trusted_mode:
            message += " The vote resolution bypass allows this vote to be marked as passed anyway."
        pre_submit = htm.div(".border.rounded.bg-warning-subtle.p-3.mb-3")[icon, message]

    # Mirrors the gate in the vote writer: no publish after podling round one
    publishes_on_pass = (
        (vote_round != 1)
        and (release.expedited or (trusted_summary is None) or tabulate.all_ballots_yes(trusted_summary))
        and (
            is_security_team
            or (
                (latest_vote_task is not None)
                and bool(latest_vote_task.task_args.get("automatic_publish_when_resolved"))
            )
        )
    )
    if (form_cls is shared.resolve.SubmitForm) and publishes_on_pass:
        publish_notice = htm.div(".border.rounded.bg-info-subtle.p-3.mb-3")[
            htpy.i(class_="bi bi-info-circle me-1"),
            "If this vote is marked as passed, the release files will be published to SVN automatically.",
        ]
        pre_submit = htm.div[pre_submit, publish_notice] if (pre_submit is not None) else publish_notice

    resolve_form = await atr.form.render(
        model_cls=form_cls,
        action=util.as_url(post.resolve.selected, project_key=release.project.key, version_key=release.version),
        submit_classes=submit_classes,
        submit_label=submit_label,
        textarea_rows=24,
        defaults=defaults,
        custom=custom,
        skip=skip,
        pre_submit=pre_submit,
    )

    commit_hash = render.commit_hash(await source.commits(release))
    return await template.render(
        "resolve-tabulated.html",
        release=release,
        commit_hash_html=str(commit_hash) if (commit_hash is not None) else "",
        tabulated_votes=details.votes if (details is not None) else {},
        summary=details.summary if (details is not None) else {},
        outcome=details.outcome if (details is not None) else "",
        resolve_form=resolve_form,
        second_round_startable=second_round_startable,
        fetch_error=fetch_error,
        mail_warnings=mail_warnings,
        template_warning=resolved_template.warning,
        vote_task_error=vote_task_error,
        archive_url=archive_url,
        cancel_only=cancel_only,
        early_completion=early_completion,
        email_context_summary=email_context_summary,
        email_context_votes=email_context_votes,
        identifications=identifications,
        interpreted_by=interpreted_by,
        unlinked_addresses=unlinked_addresses,
        trusted_ballots=trusted_ballot_rows,
        trusted_has_vote_serial=trusted_has_vote_serial,
        trusted_outcome=trusted_outcome,
        trusted_summary=trusted_summary,
        trusted_mode=is_trusted_mode,
        vote_end=vote_end,
        pass_fail_allowed=pass_fail_allowed,
        bypass_active=bypass_active,
        binding_label=binding_label,
        binding_label_inline=binding_label_inline,
        non_binding_label=non_binding_label,
    )


def _archive_lookup_error() -> str:
    return (
        "ATR could not look up the archived vote thread on lists.apache.org. "
        "Please review the vote manually and continue below."
    )


def _email_context_rows(tabulated_votes: dict[str, models.tabulate.VoteEmail]) -> list[EmailContextRow]:
    return [
        EmailContextRow(
            asf_uid_or_email=vote_detail.asf_uid_or_email,
            link_url=f"https://lists.apache.org/thread/{vote_detail.asf_eid}",
            name=vote_detail.name,
            outside_thread=vote_detail.outside_thread,
            quotation=vote_detail.quotation,
            status_label=_email_context_status_label(vote_detail.status),
            vote=_email_context_vote_label(vote_detail.vote),
        )
        for vote_detail in tabulated_votes.values()
    ]


def _email_context_status_label(status: models.tabulate.VoteStatus) -> str:
    match status:
        case models.tabulate.VoteStatus.BINDING:
            return "Email from PMC member"
        case models.tabulate.VoteStatus.FRACTIONAL:
            return "Fractional email from PMC member"
        case models.tabulate.VoteStatus.COMMITTER:
            return "Email from committer"
        case models.tabulate.VoteStatus.CONTRIBUTOR:
            return "Email from contributor"
        case models.tabulate.VoteStatus.UNKNOWN:
            return "Unknown email"


def _email_context_summary_rows(tabulated_votes: dict[str, models.tabulate.VoteEmail]) -> list[VoteCountRow]:
    counts = {status: [0, 0, 0, 0] for status in models.tabulate.VoteStatus}
    for vote_detail in tabulated_votes.values():
        count = counts[vote_detail.status]
        count[3] += 1
        match vote_detail.vote:
            case models.tabulate.Vote.YES:
                count[0] += 1
            case models.tabulate.Vote.NO:
                count[1] += 1
            case models.tabulate.Vote.ABSTAIN:
                count[2] += 1
            case models.tabulate.Vote.UNKNOWN:
                pass
    return [
        VoteCountRow(
            abstain=count[2],
            label=_email_context_status_label(status),
            no=count[1],
            total=count[3],
            yes=count[0],
        )
        for status, count in counts.items()
        if count[3] > 0
    ]


def _email_context_vote_label(vote: models.tabulate.Vote) -> str:
    match vote:
        case models.tabulate.Vote.YES:
            return "+1"
        case models.tabulate.Vote.NO:
            return "-1"
        case models.tabulate.Vote.ABSTAIN:
            return "0"
        case models.tabulate.Vote.UNKNOWN:
            return "?"


async def _result_recipients_grid(
    release: sql.Release, asf_uid: str, vote_recipient: str | None, latest_vote_task: sql.Task | None
) -> htm.Element:
    settings = await interaction.release_settings(release)
    permitted_recipients = (
        util.permitted_vote_result_recipients(
            asf_uid,
            release.committee.list_domain,
            settings=settings,
            dev_lists=await interaction.committee_dev_lists(release.committee),
        )
        if (release.committee is not None)
        else []
    )
    # Every address is shown in lower case, so one that differs only in case is not listed twice
    task_args = latest_vote_task.task_args if (latest_vote_task is not None) else {}
    original_cc = util.lower_addresses(task_args.get("email_cc", []))
    original_bcc = util.lower_addresses(task_args.get("email_bcc", []))
    # The To is shown separately and always included, so don't offer it as an
    # addable cc/bcc - that keeps the grid free of duplicate choices.
    grid_options = util.lower_addresses([*permitted_recipients, *original_cc, *original_bcc])
    if vote_recipient and (vote_recipient.lower() in grid_options):
        grid_options.remove(vote_recipient.lower())
    # The stored defaults start ticked, unless the vote already went to them
    default_cc, default_bcc = interaction.vote_result_default_recipients(release, settings)
    sent = {*original_cc, *original_bcc}
    # The link goes to the settings these defaults came from, which are the cycle's if it has its own
    query = {"tab": "vote"}
    if await interaction.release_cycle_overrides_recipients(release, sql.RecipientAction.VOTE_RESULT):
        query["cycle"] = cycles.release_cycle(release)
    settings_url = (
        util.as_url(projects.view, project_key=str(release.project.key)) + f"?{urllib.parse.urlencode(query)}#result_cc"
    )
    return htm.div[
        render.html_recipients_cc_bcc_table(
            grid_options,
            selected_cc=set(default_cc) - sent,
            selected_bcc=set(default_bcc) - sent,
            locked_cc=set(original_cc),
            locked_bcc=set(original_bcc),
        ),
        htm.div(".form-text.text-muted.mt-1")[
            "The original recipients are included and cannot be removed. Tick others to add them.",
        ],
        render.html_recipients_defaults_note(settings_url),
    ]


def _tabulation_error(error: util.FetchError | ValueError) -> str:
    if isinstance(error, util.FetchError):
        return (
            "ATR could not retrieve all of the vote emails from lists.apache.org, "
            "so automatic vote tabulation is unavailable. Please review the vote manually "
            "and continue below."
        )
    return (
        "ATR could not tabulate the archived vote thread automatically. "
        "Please review the vote manually and continue below."
    )


def _trusted_ballot_rows(
    trusted_ballot_details: list[interaction.TrustedBallotDetail],
    vote_recipient: str | None,
    expedited: bool = False,
) -> list[TrustedBallotRow]:
    rows: list[TrustedBallotRow] = []
    for detail in trusted_ballot_details:
        receipt_url = None
        if (vote_recipient is not None) and (not expedited):
            receipt_url = shared.vote.message_id_source_archive_url(detail.receipt_message_id, vote_recipient)
        rows.append(
            TrustedBallotRow(
                cast_at=format_utc(detail.cast_at),
                choice=detail.choice.value,
                is_binding=detail.is_binding,
                receipt_message_id=detail.receipt_message_id,
                receipt_url=receipt_url,
                status_label=detail.status_label,
                voter_asf_uid=detail.voter_asf_uid,
                voter_fullname=detail.voter_fullname,
            )
        )
    return rows


def _trusted_outcome(summary: interaction.TrustedVoteSummary, binding_label_inline: str) -> str:
    if tabulate.binding_vote_passes(summary.binding_votes_yes, summary.binding_votes_no):
        return f"The ATR ballot record satisfies the {binding_label_inline} vote threshold for passing."
    return f"The ATR ballot record does not satisfy the {binding_label_inline} vote threshold for passing."
