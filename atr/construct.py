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
import hashlib
import re
from collections.abc import Mapping
from typing import Final, Literal, TypedDict, overload

import atr.config as config
import atr.constants as constants
import atr.cycles as cycles
import atr.db as db
import atr.db.interaction as interaction
import atr.email_templates as email_templates
import atr.errors as errors
import atr.log as log
import atr.mail as mail
import atr.models.args as args
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.validation as validation
import atr.paths as paths
import atr.source as source
import atr.util as util

type Context = Literal[
    "announce", "announce_subject", "checklist", "finish_vote", "finish_vote_subject", "vote", "vote_subject"
]
type TemplateKind = Literal["announce_release", "finish_vote", "start_vote", "vote_comment"]

# A checklist is a page as well as part of an email, so a variable with no value is left empty in it
_CHECKLIST_DESCRIPTIONS: Final[dict[str, str]] = {"TAG": "Revision tag, if set"}
# The list that hears about every release, whether ATR made it or the watcher spotted it
_RELEASES_LIST_ADDRESS: Final[str] = "releases@tooling.apache.org"
# Security warnings carry request details, so they go to the private list rather than a public one
_SECURITY_LIST_ADDRESS: Final[str] = "private@tooling.apache.org"
_TEMPLATE_LABELS: Final[dict[TemplateKind, str]] = {
    "announce_release": "announcement email template",
    "finish_vote": "vote resolution email template",
    "start_vote": "vote email template",
    "vote_comment": "vote comment template",
}
# Still substituted in templates that use them, and no longer offered to people writing a template
_UNLISTED_VARIABLE_NAMES: Final[frozenset[str]] = frozenset({"COMMIT_PARAGRAPH"})
# A template that uses one of these needs the release to have a value for it
_VALUE_REQUIRED: Final[frozenset[str]] = frozenset({"COMMIT", "RELEASE_NOTES", "STAGING_REPOSITORIES", "TAG"})
RELEASE_NOTES_VARIABLE: Final[str] = "{{RELEASE_NOTES}}"
# For all the places in one email that have the notes, as an email can use the variable many times
RELEASE_NOTES_MAX_LENGTH: Final[int] = 100_000
_AUTOMATIC_VOTE_INSTRUCTIONS: Final[str] = (
    "Please vote on ATR at the URL above. Binding votes must be cast in ATR. Cast a non-binding vote in ATR"
    " if you want it included in the automatic decision."
)
_VOTE_INSTRUCTIONS: Final[dict[sql.VoteMode, str]] = {
    sql.VoteMode.EMAIL: "You can vote on ATR at the URL above, or manually by replying to this email.",
    sql.VoteMode.TRUSTED: "Please vote on ATR at the URL above. Binding votes must be cast in ATR.",
}


class _AnnounceSubjectValues(TypedDict):
    CYCLE: str
    MAJOR_VERSION: str
    PROJECT_NAME: str
    VERSION: str


class _AnnounceValues(TypedDict):
    BUG_DATABASE: str
    COMMITTEE: str
    CYCLE: str
    DOWNLOAD_PAGE: str
    DOWNLOAD_URL: str
    HOMEPAGE: str
    LIFECYCLE_PAGE: str
    MAILING_LISTS: str
    MAJOR_VERSION: str
    PODLING_DISCLAIMER: str
    PROJECT_NAME: str
    PROJECT_KEY: str
    REPOSITORY: str
    REVISION: str
    TAG: str
    VERSION: str
    YOUR_ASF_ID: str
    YOUR_FULL_NAME: str


class _ChecklistValues(TypedDict):
    COMMITTEE: str
    CYCLE: str
    HOMEPAGE: str
    MAJOR_VERSION: str
    PROJECT_NAME: str
    PROJECT_KEY: str
    REVIEW_URL: str
    REVISION: str
    SHORT_DESCRIPTION: str
    TAG: str
    VERSION: str


class _FinishVoteSubjectValues(TypedDict):
    COMMITTEE: str
    CYCLE: str
    MAJOR_VERSION: str
    PROJECT_NAME: str
    RESOLUTION: str
    VERSION: str


class _FinishVoteValues(TypedDict):
    ATR_TALLY: str
    COMMITTEE: str
    CYCLE: str
    MAJOR_VERSION: str
    OUTCOME: str
    PROJECT_NAME: str
    VERSION: str
    YOUR_ASF_ID: str
    YOUR_FULL_NAME: str


class _VoteSubjectValues(TypedDict):
    COMMITTEE: str
    CYCLE: str
    MAJOR_VERSION: str
    PROJECT_NAME: str
    REVISION: str
    TAG: str
    VERSION: str
    VOTE_ENDS_UTC: str


class _VoteValues(TypedDict):
    BUG_DATABASE: str
    CHECKLIST_URL: str
    COMMIT: str
    COMMIT_PARAGRAPH: str
    COMMITTEE: str
    CYCLE: str
    DURATION: str
    FIRST_ROUND_THREAD: str
    HOMEPAGE: str
    KEYS_FILE: str
    MAJOR_VERSION: str
    MANIFEST_URL: str
    PROJECT_NAME: str
    PROJECT_KEY: str
    RELEASE_CHECKLIST: str
    RELEASE_NOTES: str
    REPOSITORY: str
    REVIEW_URL: str
    REVISION: str
    STAGING_REPOSITORIES: str
    TAG: str
    VERSION: str
    VOTE_INSTRUCTIONS: str
    YOUR_ASF_ID: str
    YOUR_FULL_NAME: str


ANNOUNCE_SUBJECT_VARIABLE_NAMES: Final[frozenset[str]] = frozenset(_AnnounceSubjectValues.__required_keys__)
ANNOUNCE_VARIABLE_NAMES: Final[frozenset[str]] = frozenset(_AnnounceValues.__required_keys__)
CHECKLIST_VARIABLE_NAMES: Final[frozenset[str]] = frozenset(_ChecklistValues.__required_keys__)
FINISH_VOTE_SUBJECT_VARIABLE_NAMES: Final[frozenset[str]] = frozenset(_FinishVoteSubjectValues.__required_keys__)
FINISH_VOTE_VARIABLE_NAMES: Final[frozenset[str]] = frozenset(_FinishVoteValues.__required_keys__)
VOTE_SUBJECT_VARIABLE_NAMES: Final[frozenset[str]] = frozenset(_VoteSubjectValues.__required_keys__)
VOTE_VARIABLE_NAMES: Final[frozenset[str]] = frozenset(_VoteValues.__required_keys__)

TEMPLATE_DESCRIPTIONS: Final[dict[str, str]] = {
    "ATR_TALLY": "Vote tally block - URL, ballots, counts",
    "BUG_DATABASE": "Bug database URL",
    "CHECKLIST_URL": "URL to the release checklist",
    "COMMIT": "Source commit hash, which the release must have if the template uses this",
    "COMMIT_PARAGRAPH": "Source commit paragraph, if recorded",
    "COMMITTEE": "Committee name",
    "CYCLE": "Release cycle the version is in, empty for a project with one cycle",
    "DOWNLOAD_PAGE": "Download page URL",
    "DOWNLOAD_URL": "URL to download the release",
    "DURATION": "Vote duration in hours",
    "FIRST_ROUND_THREAD": "First round vote thread link, in podling second round votes only",
    "HOMEPAGE": "Homepage URL",
    "KEYS_FILE": "URL to the KEYS file",
    "LIFECYCLE_PAGE": "Lifecycle page URL",
    "MAILING_LISTS": "Mailing lists page URL",
    "MAJOR_VERSION": "Major version, the version up to its first dot",
    "MANIFEST_URL": "URL to the file manifest for the voted ATR revision",
    "OUTCOME": "Vote outcome - 'passed' or 'failed'",
    "PODLING_DISCLAIMER": "Podling incubation disclaimer",
    "PROJECT_NAME": "Project name",
    "PROJECT_KEY": "ATR key for the project",
    "RELEASE_CHECKLIST": "Release checklist content",
    "RELEASE_NOTES": "Text about this release, which must be given when starting the vote if the template uses this",
    "REPOSITORY": "Source repository URLs",
    "RESOLUTION": "Vote result in capitals - 'PASSED', 'FAILED' or 'CANCELLED'",
    "REVIEW_URL": "URL to review the release",
    "REVISION": "Revision number",
    "SHORT_DESCRIPTION": "Short project description",
    "STAGING_REPOSITORIES": (
        "Addresses of the staging repositories recorded for the release, one per line."
        " There must be at least one if the template uses this"
    ),
    "TAG": "Revision tag, which the revision must have if the template uses this",
    "VERSION": "Version name",
    "VOTE_ENDS_UTC": "Vote end date and time in UTC",
    "VOTE_INSTRUCTIONS": "How to cast a vote, according to the vote mode",
    "YOUR_ASF_ID": "Your Apache UID",
    "YOUR_FULL_NAME": "Your full name",
}


START_VOTE_EXPEDITED_DEFAULT: Final[str] = """Hello {{COMMITTEE}},

I'd like to call an expedited vote on releasing the following artifacts as
Apache {{PROJECT_NAME}} {{VERSION}}. This vote is being conducted using
the Apache Trusted Releases (ATR) platform.

The release candidate page, including downloads, can be found at:

  {{REVIEW_URL}}

The file manifest for ATR revision {{REVISION}}, including file digests,
can be found at:

  {{MANIFEST_URL}}

The release artifacts are signed with one or more OpenPGP keys from:

  {{KEYS_FILE}}

Please review the release candidate and cast your vote on ATR at the URL
above. Votes are recorded by ATR, so replies to this email are not counted.

This is an expedited vote. There is no minimum voting period, and a PMC
member will resolve it manually once it has the required binding +1 votes.

{{RELEASE_CHECKLIST}}
Thanks,
{{YOUR_FULL_NAME}} ({{YOUR_ASF_ID}})
"""


class NoValueError(errors.ASFQuartException):
    """A template that uses a variable which must have a value, for a release that has none."""

    def __init__(self, names: list[str]) -> None:
        super().__init__(no_value_message(names), errorcode=409)


class ReleaseNotesTooLongError(errors.ASFQuartException):
    """Release notes that would take up too much of a vote email, counting each place that has them."""

    def __init__(self) -> None:
        super().__init__(
            f"The release notes would add more than {RELEASE_NOTES_MAX_LENGTH:,} characters to the email", errorcode=400
        )


@dataclasses.dataclass
class AnnounceReleaseOptions:
    asfuid: str
    fullname: str
    project_key: safe.ProjectKey
    version_key: safe.VersionKey
    revision_number: safe.RevisionNumber


@dataclasses.dataclass
class StartVoteOptions:
    asfuid: str
    fullname: str
    project_key: safe.ProjectKey
    version_key: safe.VersionKey
    revision_number: safe.RevisionNumber
    vote_duration: int
    first_round_thread_id: str | None = None
    # RELEASE_NOTES_VARIABLE itself keeps the variable in the email, for a form to fill in later
    release_notes: str = ""


@dataclasses.dataclass(frozen=True)
class ResolvedTemplate:
    body: str
    # Set when a configured template URL could not be used and body is the default template instead
    warning: str | None = None


async def announce_release_default(project_key: safe.ProjectKey) -> str:
    async with db.session() as data:
        project = await data.project(
            key=str(project_key), status=sql.ProjectStatus.ACTIVE, _release_policy=True
        ).demand(RuntimeError(f"Project {project_key} not found"))

    return project.policy_announce_release_template


async def announce_release_subject_and_body(
    subject: str, body: str, options: AnnounceReleaseOptions, missing: list[str] | None = None
) -> tuple[str, str]:
    """The subject and body of an announcement, from templates.

    Raises NoValueError if a variable that must have a value has none. If a list is given as missing,
    the names of those variables are added to it and nothing is raised.
    """
    async with db.session() as data:
        release = await data.release(
            project_key=str(options.project_key),
            version=str(options.version_key),
            _project=True,
            _committee=True,
            _project_release_policy=True,
            phase=sql.ReleasePhase.RELEASE_PREVIEW,
        ).demand(RuntimeError(f"Release {options.project_key} {options.version_key} not found"))
        if not release.committee:
            raise RuntimeError(f"Release {options.project_key} {options.version_key} has no committee")
        committee = release.committee

        revision = await data.revision(release_key=release.key, number=str(options.revision_number)).get()
        revision_number = revision.number if revision else ""
        revision_tag = revision.tag if (revision and revision.tag) else ""

    project = release.project
    project_display_name = project.short_display_name if project else str(options.project_key)
    cycle = cycles.cycle_text(project, str(options.version_key))
    download_relpath = paths.committee_dist_relpath(committee, await effective_download_path_suffix(release))
    download_url = f"{paths.downloads_url(download_relpath)}/"

    values: _AnnounceValues = {
        "BUG_DATABASE": project.bug_database or "",
        "COMMITTEE": committee.display_name,
        "CYCLE": cycle,
        "DOWNLOAD_PAGE": cycles.download_page_for_version(project, str(options.version_key)),
        "DOWNLOAD_URL": download_url,
        "HOMEPAGE": project.homepage or "",
        "LIFECYCLE_PAGE": project.lifecycle_page or "",
        "MAILING_LISTS": project.mailing_lists or "",
        "MAJOR_VERSION": major_version(str(options.version_key)),
        "PODLING_DISCLAIMER": _podling_disclaimer(project, committee),
        "PROJECT_NAME": project_display_name,
        "PROJECT_KEY": project.key,
        "REPOSITORY": "\n".join(project.repositories),
        "REVISION": revision_number,
        "TAG": revision_tag,
        "VERSION": str(options.version_key),
        "YOUR_ASF_ID": options.asfuid,
        "YOUR_FULL_NAME": options.fullname,
    }
    subject_values: _AnnounceSubjectValues = {
        "CYCLE": cycle,
        "MAJOR_VERSION": major_version(str(options.version_key)),
        "PROJECT_NAME": project_display_name,
        "VERSION": str(options.version_key),
    }
    _require_values([(subject, subject_values), (body, values)], missing)
    subject = _substitute(subject, subject_values, "announce_subject")
    body = _substitute(body, values, "announce")
    return subject, body


async def announce_release_subject_default(project_key: safe.ProjectKey, version_key: safe.VersionKey) -> str:
    settings = await interaction.version_settings(str(project_key), str(version_key))
    return settings.policy_announce_release_subject


def announce_subject_template_variables() -> list[tuple[str, str]]:
    return [(name, TEMPLATE_DESCRIPTIONS[name]) for name in sorted(ANNOUNCE_SUBJECT_VARIABLE_NAMES)]


def announce_template_variables() -> list[tuple[str, str]]:
    return [(name, TEMPLATE_DESCRIPTIONS[name]) for name in sorted(ANNOUNCE_VARIABLE_NAMES)]


def checklist_body(
    markdown: str,
    project: sql.Project,
    version_key: safe.VersionKey,
    committee: sql.Committee,
    revision: sql.Revision | None,
) -> str:
    import atr.get.vote as vote

    revision_number = revision.number if revision else ""
    revision_tag = revision.tag if (revision and revision.tag) else ""
    review_path = util.as_url(vote.selected, project_key=project.key, version_key=version_key)
    review_url = util.absolute_url(review_path)

    values: _ChecklistValues = {
        "COMMITTEE": committee.display_name,
        "CYCLE": cycles.cycle_text(project, str(version_key)),
        "HOMEPAGE": project.homepage or "",
        "MAJOR_VERSION": major_version(str(version_key)),
        "PROJECT_NAME": project.short_display_name,
        "PROJECT_KEY": project.key,
        "REVIEW_URL": review_url,
        "REVISION": revision_number,
        "SHORT_DESCRIPTION": project.short_description or "",
        "TAG": revision_tag,
        "VERSION": str(version_key),
    }
    return _substitute(markdown, values, "checklist")


def checklist_template_variables() -> list[tuple[str, str]]:
    descriptions = TEMPLATE_DESCRIPTIONS | _CHECKLIST_DESCRIPTIONS
    return [(name, descriptions[name]) for name in sorted(CHECKLIST_VARIABLE_NAMES)]


def finish_vote_body(body: str, values: _FinishVoteValues) -> str:
    return re.sub(r"\n{3,}", "\n\n", _substitute(body, values, "finish_vote"))


def finish_vote_subject(subject: str, project: sql.Project, version: str, resolution: str) -> str:
    """The subject of a vote result email, from a template.

    An empty resolution leaves its variable in place, for the resolve form to show
    until someone picks a result.
    """
    values: _FinishVoteSubjectValues = {
        "COMMITTEE": project.committee.display_name if project.committee else "",
        "CYCLE": cycles.cycle_text(project, version),
        "MAJOR_VERSION": major_version(version),
        "PROJECT_NAME": project.short_display_name,
        "RESOLUTION": resolution.upper() if resolution else "{{RESOLUTION}}",
        "VERSION": version,
    }
    return _substitute(subject, values, "finish_vote_subject")


def finish_vote_subject_template_variables() -> list[tuple[str, str]]:
    return [(name, TEMPLATE_DESCRIPTIONS[name]) for name in sorted(FINISH_VOTE_SUBJECT_VARIABLE_NAMES)]


def finish_vote_template_variables() -> list[tuple[str, str]]:
    return [(name, TEMPLATE_DESCRIPTIONS[name]) for name in sorted(FINISH_VOTE_VARIABLE_NAMES)]


def first_draft_notification(
    committee: sql.Committee,
    project: sql.Project,
    version: str,
    asf_uid: str,
    started: datetime.datetime,
) -> args.Send:
    # Goes to the Tooling team, so someone can offer the committee help with its first
    # release. An automated welcome to the project's own list is worth considering.
    subject = f"First draft release in ATR: {committee.display_name}"
    body = (
        f"{committee.display_name} has started its first draft release in ATR.\n\n"
        f"Project: {project.short_display_name}\n"
        f"Version: {version}\n"
        f"Started by: {asf_uid}\n"
        f"Started: {util.format_datetime(started)}\n"
    )
    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=_SECURITY_LIST_ADDRESS,
        subject=subject,
        body=body,
        in_reply_to=None,
        footer_category=mail.MailFooterCategory.AUTO,
    )


def infrastructure_failure_notification(
    label: str,
    error: str,
    failed: datetime.datetime,
    suppressed: int,
) -> args.Send:
    tasks_url = util.absolute_url("/admin/system?tab=tasks")
    subject = f"ATR check failing on {config.get().APP_HOST}: {label}"
    body = (
        "A check failed for a reason that is not the release's fault.\n\n"
        f"Check: {label}\n"
        f"Error: {error}\n"
        f"Time: {util.format_datetime(failed)}\n"
        f"Earlier failures with this error not emailed: {suppressed}\n\n"
        f"{tasks_url}\n"
    )
    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=mail.INFRASTRUCTURE_ALERT_ADDRESS,
        subject=subject,
        body=body,
        in_reply_to=None,
        footer_category=mail.MailFooterCategory.AUTO,
    )


def major_version(version: str) -> str:
    return cycles.major_version(version)


def no_value_message(names: list[str]) -> str:
    return f"The following template variables have no value to substitute: {', '.join(names)}"


def no_value_warning(names: list[str]) -> str:
    """What a page says above an email that was built with nothing where these variables were."""
    return f"{no_value_message(names)}. The email below has nothing in their place."


def release_notification(
    committee: sql.Committee,
    project: sql.Project,
    version: str,
    released: datetime.datetime,
    detected: bool = False,
    superseded_draft: bool = False,
) -> args.Send:
    # A detected release is one the watcher found published in the dist area rather than
    # one ATR made itself, so it's named as such and the body says where it came from
    url = config.get().RELEASE_CATALOG_URL
    catalogue_url = f"{url}{project.key}"

    if detected:
        subject = f"Detected release: {project.short_display_name} {version}"
        provenance = "This release was detected in the distribution area; it was not published through ATR.\n\n"
    else:
        subject = f"{committee.display_name} Released {project.short_display_name} {version}"
        provenance = ""
    if superseded_draft:
        # The watcher found this published outside ATR while ATR still held an unfinished
        # draft or candidate for the same version, so it removed that draft - the email says so
        provenance += (
            "ATR held an in-progress draft or candidate for this version, "
            "which has been removed in favour of the published release.\n\n"
        )
    body = (
        f"{committee.display_name} has released {project.short_display_name} {version}.\n\n"
        f"{provenance}"
        f"Committee: {committee.display_name}\n"
        f"Project: {project.short_display_name}\n"
        f"Version: {version}\n"
        f"Released: {util.format_datetime(released)}\n\n"
        f"The release artifacts and their download links are catalogued at:\n\n"
        f"  {catalogue_url}\n"
    )
    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=_RELEASES_LIST_ADDRESS,
        subject=subject,
        body=body,
        in_reply_to=None,
        footer_category=mail.MailFooterCategory.AUTO,
    )


def release_archival_notification(
    committee: sql.Committee,
    project: sql.Project,
    version: str,
    archived: datetime.datetime,
) -> args.Send:
    # The watcher archives a release when its directory (or its source artifact) leaves the
    # dist area - a strong but inferred signal rather than an ATR action - so the message says
    # where the signal came from, the same way the detected-release notification does
    url = config.get().RELEASE_CATALOG_URL
    catalogue_url = f"{url}{project.key}"

    subject = f"Detected archival: {project.short_display_name} {version}"
    body = (
        f"{committee.display_name} archived {project.short_display_name} {version}.\n\n"
        f"This archival was detected in the distribution area; it was not made through ATR.\n\n"
        f"Committee: {committee.display_name}\n"
        f"Project: {project.short_display_name}\n"
        f"Version: {version}\n"
        f"Archived: {util.format_datetime(archived)}\n\n"
        f"The release is now catalogued as archived at:\n\n"
        f"  {catalogue_url}\n"
    )

    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=_RELEASES_LIST_ADDRESS,
        subject=subject,
        body=body,
        in_reply_to=None,
        footer_category=mail.MailFooterCategory.AUTO,
    )


async def start_vote_default(project_key: safe.ProjectKey) -> str:
    async with db.session() as data:
        project = await data.project(
            key=str(project_key), status=sql.ProjectStatus.ACTIVE, _release_policy=True
        ).demand(RuntimeError(f"Project {project_key} not found"))

    return project.policy_start_vote_template


async def start_vote_subject_and_body(
    subject: str, body: str, options: StartVoteOptions, missing: list[str] | None = None
) -> tuple[str, str]:
    """The subject and body of a vote email, from templates.

    Raises NoValueError if a variable that must have a value has none, and ReleaseNotesTooLongError if the
    release notes are too long. If a list is given as missing, the names of those variables are added to it
    and nothing is raised. Release notes that are too long are then left out.
    """
    import atr.get.checklist as checklist
    import atr.get.manifest as manifest
    import atr.get.vote as vote

    async with db.session() as data:
        # Do not limit by phase, as it may be at RELEASE_CANDIDATE already
        release = await data.release(
            project_key=str(options.project_key),
            version=str(options.version_key),
            _project=True,
            _committee=True,
            _project_release_policy=True,
        ).demand(RuntimeError(f"Release {options.project_key} {options.version_key} not found"))
        if not release.committee:
            raise RuntimeError(f"Release {options.project_key} {options.version_key} has no committee")
        committee = release.committee

        revision = await data.revision(release_key=release.key, number=str(options.revision_number)).get()
        revision_number = revision.number if revision else ""
        revision_tag = revision.tag if (revision and revision.tag) else ""
        distributions = await data.distribution(release_key=release.key).all()
        staging_repositories = sorted({row.staging_repository for row in distributions if row.staging_repository})
    commits = await source.commits(release, options.revision_number)
    commit = source.commits_text(commits)

    checklist_path = util.as_url(
        checklist.selected, project_key=str(options.project_key), version_key=str(options.version_key)
    )
    checklist_url = util.absolute_url(checklist_path)
    review_path = util.as_url(vote.selected, project_key=str(options.project_key), version_key=str(options.version_key))
    review_url = util.absolute_url(review_path)
    manifest_path = util.as_url(
        manifest.selected,
        project_key=str(options.project_key),
        version_key=str(options.version_key),
        revision_number=options.revision_number,
    )
    project = release.project
    project_display_name = project.short_display_name if project else str(options.project_key)
    vote_end = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=options.vote_duration)
    vote_end_str = f"{vote_end.day} {vote_end.strftime('%b %H:%M')} UTC"

    checklist_content = (await interaction.release_settings(release)).policy_release_checklist

    if checklist_content and project:
        checklist_content = checklist_body(
            checklist_content,
            project=project,
            version_key=options.version_key,
            committee=committee,
            revision=revision,
        )

    first_round_paragraph = ""
    if options.first_round_thread_id is not None:
        first_round_paragraph = (
            "\nThe first round vote thread is archived at:\n\n"
            f"  https://lists.apache.org/thread/{options.first_round_thread_id}\n"
        )

    cycle = cycles.cycle_text(project, str(options.version_key))
    subject_values: _VoteSubjectValues = {
        "COMMITTEE": committee.display_name,
        "CYCLE": cycle,
        "MAJOR_VERSION": major_version(str(options.version_key)),
        "PROJECT_NAME": project_display_name,
        "REVISION": revision_number,
        "TAG": revision_tag,
        "VERSION": str(options.version_key),
        "VOTE_ENDS_UTC": vote_end_str,
    }
    body_values: _VoteValues = {
        "BUG_DATABASE": project.bug_database or "",
        "CHECKLIST_URL": checklist_url,
        "COMMIT": commit,
        "COMMIT_PARAGRAPH": (f"\nThe recorded source commit is:\n\n  {commit}\n" if (len(commits) == 1) else ""),
        "COMMITTEE": committee.display_name,
        "CYCLE": cycle,
        "DURATION": str(options.vote_duration or "an unlimited number of"),
        "FIRST_ROUND_THREAD": first_round_paragraph,
        "HOMEPAGE": project.homepage or "",
        "KEYS_FILE": paths.committee_keys_url(committee),
        "MAJOR_VERSION": major_version(str(options.version_key)),
        "MANIFEST_URL": util.absolute_url(manifest_path),
        "PROJECT_NAME": project_display_name,
        "PROJECT_KEY": project.key,
        "RELEASE_CHECKLIST": checklist_content,
        "RELEASE_NOTES": _release_notes_text(options.release_notes),
        "REPOSITORY": "\n".join(project.repositories),
        "REVIEW_URL": review_url,
        "REVISION": revision_number,
        "STAGING_REPOSITORIES": "\n".join(staging_repositories),
        "TAG": revision_tag,
        "VERSION": str(options.version_key),
        "VOTE_INSTRUCTIONS": _vote_instructions(release, committee),
        "YOUR_ASF_ID": options.asfuid,
        "YOUR_FULL_NAME": options.fullname,
    }
    _require_values([(subject, subject_values), (body, body_values)], missing)
    if not _release_notes_fit(body, body_values["RELEASE_NOTES"]):
        if missing is None:
            raise ReleaseNotesTooLongError()
        missing.append("RELEASE_NOTES")
        body_values["RELEASE_NOTES"] = ""
    subject = _substitute(subject, subject_values, "vote_subject")
    body = _substitute(body, body_values, "vote")
    return subject, body


async def start_vote_subject_default(project_key: safe.ProjectKey, version_key: safe.VersionKey) -> str:
    settings = await interaction.version_settings(str(project_key), str(version_key))
    return settings.policy_start_vote_subject


async def effective_download_path_suffix(release: sql.Release) -> safe.RelPath | None:
    """The suffix a release publishes to: an explicit per-release override if set,
    otherwise the default for the release's cycle. Both are templates, resolved for this release."""
    override = release.download_path_suffix
    if override == "":
        # An empty override is a deliberate choice of the distribution root
        return None
    if override is not None:
        template = override
    else:
        template = (await interaction.release_settings(release)).policy_download_path_suffix
    return resolve_download_path_suffix(
        template=template,
        project_key=release.project.key,
        version=release.version,
        # A top level project shares its key with its committee
        is_top_level=(release.project.key == release.project.committee_key),
    )


def publish_location_directory(committee: sql.Committee | None) -> str:
    if committee is None:
        return ""
    return util.publish_location(committee, None)


def publish_location_error(entered: str) -> str | None:
    try:
        validation.validate_download_path_suffix(entered)
    except ValueError as e:
        return str(e)
    return None


def publish_location_preview(
    project: sql.Project,
    committee: sql.Committee,
    version: str,
    entered: str,
    settings: sql.PolicySettings,
    *,
    at_start: bool,
    at_policy: bool = False,
) -> str | None:
    """Where a release would be published for a publish location as typed into a form,
    or None when the version or the location isn't usable yet. The settings are the ones
    a release of this version would use."""
    if util.version_key_error(version):
        return None
    # The start form is pre-filled with the project's policy, and a value left as it was defers to
    # the policy for the version's cycle. Anywhere else, and for any other value, empty means the
    # committee directory
    if at_start and (entered == project.policy_download_path_suffix):
        template = settings.policy_download_path_suffix
    elif (not entered.strip()) and (not at_policy):
        return util.publish_location(committee, None)
    else:
        template = entered
    try:
        validation.validate_download_path_suffix(template)
        suffix = resolve_download_path_suffix(
            template=template,
            project_key=project.key,
            version=version,
            is_top_level=(project.key == project.committee_key),
        )
    except ValueError:
        return None
    return util.publish_location(committee, suffix)


async def publish_location_for_release(
    release: sql.Release, suffix: safe.RelPath | None
) -> tuple[str | None, tuple[str, str] | None]:
    """Where a release publishes to for a resolved suffix, and its mismatch with the last release if any."""
    committee = release.committee
    if committee is None:
        return None, None
    location = util.publish_location(committee, suffix)
    return location, await publish_location_mismatch(release.project.key, release.version, location)


async def publish_location_mismatch(
    project_key: str, version: str, location: str | None, *, include_version: bool = False
) -> tuple[str, str] | None:
    """The project's last catalogued release and where it is, when the location a new release
    would publish to doesn't follow the same layout."""
    if location is None:
        return None
    previous = await interaction.latest_catalogued_directory(project_key, "" if include_version else version)
    if previous is None:
        return None
    previous_version, directory = previous
    previous_location = util.dist_location(directory)
    # Where the last release's layout would put this version
    expected = previous_location.replace(previous_version, version)
    if expected == location:
        return None
    # A catalogued file can sit in a subdirectory of its release, such as binaries/, which is
    # the same layout. A versioned directory that the new location lacks is not
    if expected.startswith(location) and (version not in expected.removeprefix(location)):
        return None
    return previous_version, previous_location


def publish_location_pattern(project: sql.Project, committee: sql.Committee, entered: str) -> str | None:
    if publish_location_error(entered):
        return None
    template = entered.strip()
    if (not template) and (project.key != project.committee_key):
        template = "{{PROJECT_KEY}}-{{VERSION}}"
    pattern = template.replace("{{PROJECT_KEY}}", project.key).strip("/")
    directory = util.publish_location(committee, None)
    return f"{directory}{pattern}/" if pattern else directory


def publish_location_repeat(committee: sql.Committee, entered: str) -> tuple[str, str] | None:
    location = entered.strip()
    directory = util.publish_location(committee, None)
    relpath = f"{paths.committee_dist_relpath(committee)}/"
    for repeated in (directory, directory.removeprefix("dist/"), relpath, f"{committee.key}/"):
        fixed = location.removeprefix(repeated)
        if fixed and (fixed != location):
            return repeated, fixed
    return None


def publish_location_shown(
    directory: str,
    entered: str,
    location: str | None,
    *,
    error: str | None,
    repeat: tuple[str, str] | None,
    mismatch: tuple[str, str] | None,
) -> bool:
    if error or repeat or mismatch:
        return True
    # An empty field stands for a default that the field itself doesn't spell out
    if not entered.strip():
        return True
    if location is None:
        return "{{" in entered
    return location.rstrip("/") != f"{directory}{entered.strip()}".rstrip("/")


def resolve_download_path_suffix(
    *, template: str, project_key: str, version: str, is_top_level: bool
) -> safe.RelPath | None:
    resolved = template.strip()
    if resolved:
        resolved = resolved.replace("{{MAJOR_VERSION}}", major_version(version))
        resolved = resolved.replace("{{PROJECT_KEY}}", project_key).replace("{{VERSION}}", version)
        return safe.RelPath(resolved)
    if is_top_level:
        return None
    return safe.RelPath(f"{project_key}-{version}")


async def resolve_template(release: sql.Release, kind: TemplateKind) -> ResolvedTemplate:
    """Get the template for an email form, from the template URL for the release's cycle if it has one."""
    settings = await interaction.release_settings(release)
    url, inline = _template_url_and_inline(settings, kind)
    if not url:
        return ResolvedTemplate(inline)

    try:
        return ResolvedTemplate(await email_templates.fetch(url))
    except email_templates.EmailTemplateError as e:
        label = _TEMPLATE_LABELS[kind]
        log.warning(f"Could not fetch {label} for {release.project_key} from {url}: {e}")
        return ResolvedTemplate(
            _template_default(settings, kind),
            warning=(
                f"Could not fetch the {label} from {url}: {e}. The default template is shown instead, which may"
                " not be what your project normally uses. Check it carefully before sending."
            ),
        )


def self_test_notification(failures: dict[str, str]) -> args.Send:
    host = config.get().APP_HOST
    subject = f"ATR self-test passing again on {host}"
    body = f"Every self-test probe on {host} now passes.\n"
    if failures:
        failed = "".join(f"  {name}: {detail}\n" for name, detail in failures.items())
        system_url = util.absolute_url("/admin/system?tab=configuration")
        subject = f"ATR self-test failed on {host}: {', '.join(failures)}"
        body = f"The ATR self-test is failing on {host}.\n\nFailed:\n{failed}\n{system_url}\n"
    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=mail.INFRASTRUCTURE_ALERT_ADDRESS,
        subject=subject,
        body=body,
        in_reply_to=None,
        footer_category=mail.MailFooterCategory.AUTO,
    )


def suspicious_keys_notification(committee_key: str, revision: int, committer: str, findings: list[str]) -> args.Send:
    host = config.get().APP_HOST
    listed = "".join(f"  {finding}\n" for finding in findings)
    subject = f"Suspicious KEYS change for {committee_key} in dist r{revision} on {host}"
    body = (
        f"{committer} changed the {committee_key} KEYS file in dist r{revision}.\n"
        "These keys that the commit added look wrong:\n\n"
        f"{listed}\n"
        "To see the change:\n\n"
        f"  svn diff -c {revision} {constants.SVN_DIST_ROOT_URL}/release\n"
    )
    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=mail.INFRASTRUCTURE_ALERT_ADDRESS,
        subject=subject,
        body=body,
        in_reply_to=None,
        footer_category=mail.MailFooterCategory.AUTO,
    )


def system_token_expiry_notification(
    label: str | None, created_by: str, expires: datetime.datetime, days_left: int
) -> args.Send:
    host = config.get().APP_HOST
    name = label or "unlabelled"
    noun = util.plural(days_left, "day")
    tokens_url = util.absolute_url("/admin/users?tab=system-tokens")
    subject = f"ATR system token {name!r} expires in {noun} on {host}"
    body = (
        f"The system token {name!r} on {host} expires in {noun}.\n\n"
        f"Created by: {created_by}\n"
        f"Expires: {util.format_datetime(expires)}\n\n"
        "Rotating the token replaces its secret straight away, so the service using it\n"
        "stops working until it has the new one. Rotate it from:\n\n"
        f"  {tokens_url}\n"
    )
    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=mail.INFRASTRUCTURE_ALERT_ADDRESS,
        subject=subject,
        body=body,
        in_reply_to=None,
        footer_category=mail.MailFooterCategory.AUTO,
    )


def template_hash(template: str) -> str:
    """Compute a hash of a template for verification."""
    return hashlib.sha256(template.encode()).hexdigest()


def trusted_publisher_failure_notification(
    reason: str,
    detail: str,
    failed: datetime.datetime,
    source_ip: str | None,
    suppressed: int,
) -> args.Send:
    # Anyone can trigger these without logging in, so the caller throttles them and
    # the body says how many similar failures were left out since the last warning
    subject = f"Trusted Publisher authentication failure: {reason}"
    body = (
        "ATR rejected a Trusted Publisher authentication attempt.\n\n"
        f"Reason: {reason}\n"
        f"Time: {util.format_datetime(failed)}\n"
        f"Source IP: {source_ip or 'unknown'}\n"
        f"Earlier failures with this reason not emailed: {suppressed}\n\n"
        "Detail (from the request, so not to be trusted):\n\n"
        f"  {detail}\n\n"
        "Every failure is recorded in the authentication log.\n"
    )
    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=_SECURITY_LIST_ADDRESS,
        subject=subject,
        body=body,
        in_reply_to=None,
        footer_category=mail.MailFooterCategory.AUTO,
    )


def unknown_template_variables(text: str, names: frozenset[str]) -> list[str]:
    found = re.findall(r"\{\{([A-Za-z0-9_]+)\}\}", text)
    return sorted({name for name in found if name not in names})


def unmanaged_release_warning(
    committee: sql.Committee,
    project: sql.Project,
    version: str,
    released: datetime.datetime,
) -> args.Send:
    # The project's last release went through ATR, so a release turning up in dist without
    # it is either someone going round the process or someone else using their credentials.
    # The PMC gets it directly and the security list is copied, so nobody has to notice it
    # in the releases feed. Outside production only the security list is told - a dev or
    # staging instance shouldn't be writing to a real PMC's private list
    url = config.get().RELEASE_CATALOG_URL
    subject = f"Unmanaged release: {project.short_display_name} {version}"
    body = (
        f"{project.short_display_name} {version} was committed to the distribution area directly, "
        "not through ATR.\n\n"
        f"The previous {project.short_display_name} release went through ATR, and this one has had "
        "no checks run and no vote recorded in ATR. If the PMC did not intend to publish this way, "
        "please treat it as a possible compromise and check who made the commit.\n\n"
        f"Committee: {committee.display_name}\n"
        f"Project: {project.short_display_name}\n"
        f"Version: {version}\n"
        f"Committed: {util.format_datetime(released)}\n\n"
        f"Catalogue entry:\n\n"
        f"  {url}{project.key}\n"
    )
    if config.get().ATR_STATUS == "ALPHA":
        email_to = _SECURITY_LIST_ADDRESS
        email_cc: list[str] = []
    else:
        email_to = f"private@{committee.list_domain}"
        email_cc = [_SECURITY_LIST_ADDRESS]
    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=email_to,
        subject=subject,
        body=body,
        in_reply_to=None,
        email_cc=email_cc,
        footer_category=mail.MailFooterCategory.AUTO,
    )


def validate_template_variables(value: str, names: frozenset[str]) -> str:
    unknown = unknown_template_variables(value, names)
    if unknown:
        noun = util.plural(len(unknown), "variable", include_count=False)
        raise ValueError(f"Unknown template {noun}: {', '.join(unknown)}")
    return value


def vote_body_with_release_notes(body: str, release_notes: str, second_round_template: str = "") -> str:
    """The body of a vote email from the start vote form, with the release notes in place of their variable.

    A podling's second round email is built from its template later, with the same release notes.
    Raises ValueError if the notes are missing, too long, or not used by either email.
    """
    text = _release_notes_text(release_notes)
    in_body = RELEASE_NOTES_VARIABLE in body
    in_second_round = RELEASE_NOTES_VARIABLE in second_round_template
    if text and (not in_body) and (not in_second_round):
        raise ValueError(f"The email has no {RELEASE_NOTES_VARIABLE} to replace with the release notes")
    if (not text) and in_second_round:
        raise ValueError("Enter the release notes, as the second round vote email uses them")
    if (not text) and in_body:
        raise ValueError(f"Enter the release notes, or remove {RELEASE_NOTES_VARIABLE} from the email")
    if not (_release_notes_fit(body, text) and _release_notes_fit(second_round_template, text)):
        raise ValueError(str(ReleaseNotesTooLongError()))
    return body.replace(RELEASE_NOTES_VARIABLE, text)


def vote_subject_template_variables() -> list[tuple[str, str]]:
    return [(name, TEMPLATE_DESCRIPTIONS[name]) for name in sorted(VOTE_SUBJECT_VARIABLE_NAMES)]


def vote_template_variables() -> list[tuple[str, str]]:
    return [(name, TEMPLATE_DESCRIPTIONS[name]) for name in sorted(VOTE_VARIABLE_NAMES - _UNLISTED_VARIABLE_NAMES)]


def _podling_disclaimer(project: sql.Project, committee: sql.Committee) -> str:
    if not committee.is_podling:
        return ""
    project_name = project.name or str(project.key)
    return (
        f"\nDISCLAIMER: Apache {project_name} is an effort undergoing "
        "incubation at The Apache Software Foundation (ASF), sponsored "
        "by the Apache Incubator. Incubation is required of all newly "
        "accepted projects until a further review indicates that the "
        "infrastructure, communications, and decision making process "
        "have stabilized in a manner consistent with other successful "
        "ASF projects. While incubation status is not necessarily a "
        "reflection of the completeness or stability of the code, it "
        "does indicate that the project has yet to be fully endorsed "
        "by the ASF.\n"
    )


def _release_notes_fit(body: str, text: str) -> bool:
    return (body.count(RELEASE_NOTES_VARIABLE) * len(text)) <= RELEASE_NOTES_MAX_LENGTH


def _release_notes_text(release_notes: str) -> str:
    # A browser sends CRLF, and a file usually ends with a newline that the template has already
    return release_notes.replace("\r\n", "\n").rstrip()


def _require_values(templates: list[tuple[str, Mapping[str, object]]], missing: list[str] | None) -> None:
    empty: set[str] = set()
    for text, values in templates:
        for name in _VALUE_REQUIRED:
            if (name in values) and (not values[name]) and (f"{{{{{name}}}}}" in text):
                empty.add(name)
    if not empty:
        return
    if missing is None:
        raise NoValueError(sorted(empty))
    missing.extend(sorted(empty))


def _template_default(settings: sql.PolicySettings, kind: TemplateKind) -> str:
    match kind:
        case "announce_release":
            return settings.policy_announce_release_default
        case "finish_vote":
            return settings.policy_finish_vote_default
        case "start_vote":
            return settings.policy_start_vote_default
        case "vote_comment":
            return ""


def _template_url_and_inline(settings: sql.PolicySettings, kind: TemplateKind) -> tuple[str, str]:
    match kind:
        case "announce_release":
            return settings.policy_announce_release_template_url.strip(), settings.policy_announce_release_template
        case "finish_vote":
            return settings.policy_finish_vote_template_url.strip(), settings.policy_finish_vote_template
        case "start_vote":
            return settings.policy_start_vote_template_url.strip(), settings.policy_start_vote_template
        case "vote_comment":
            return settings.policy_vote_comment_template_url.strip(), settings.policy_vote_comment_template


@overload
def _substitute(text: str, values: _AnnounceSubjectValues, context: Literal["announce_subject"]) -> str: ...
@overload
def _substitute(text: str, values: _AnnounceValues, context: Literal["announce"]) -> str: ...
@overload
def _substitute(text: str, values: _ChecklistValues, context: Literal["checklist"]) -> str: ...
@overload
def _substitute(text: str, values: _FinishVoteValues, context: Literal["finish_vote"]) -> str: ...
@overload
def _substitute(text: str, values: _FinishVoteSubjectValues, context: Literal["finish_vote_subject"]) -> str: ...
@overload
def _substitute(text: str, values: _VoteSubjectValues, context: Literal["vote_subject"]) -> str: ...
@overload
def _substitute(text: str, values: _VoteValues, context: Literal["vote"]) -> str: ...
def _substitute(text: str, values: Mapping[str, object], context: Context) -> str:
    _ = context  # marks as unused for pyright - we're using the value to pick the right overload
    if not values:
        return text
    names = "|".join(re.escape(name) for name in values)
    pattern = re.compile(r"\{\{(" + names + r")\}\}")
    return pattern.sub(lambda match: str(values[match.group(1)]), text)


def _vote_instructions(release: sql.Release, committee: sql.Committee) -> str:
    if (release.effective_vote_mode == sql.VoteMode.TRUSTED) and committee.effective_automatic_vote_resolution:
        return _AUTOMATIC_VOTE_INSTRUCTIONS
    return _VOTE_INSTRUCTIONS[release.effective_vote_mode]
