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

import asyncio
import collections
import dataclasses
import datetime
import hashlib
import json
import os
import pathlib
import statistics
import string
import sys
import time
import urllib.parse
from collections.abc import Iterable, Iterator, Sequence
from typing import Annotated, Any, Final, Literal, NamedTuple, Self

import aiofiles.os
import aiohttp
import aioshutil
import asfquart
import htpy
import jwt
import markupsafe
import noisysecrets
import openpgp.composed
import pydantic
import quart
import quart.datastructures as datastructures
import sqlalchemy
import sqlmodel
import werkzeug.exceptions as exceptions
import yaml

import atr.blueprints.admin as admin
import atr.cache as cache
import atr.catalog_site as catalog_site
import atr.config as config
import atr.db as db
import atr.db.interaction as interaction
import atr.errors as errors
import atr.form as form
import atr.get as get
import atr.htm as htm
import atr.jwtoken as jwtoken
import atr.ldap as ldap
import atr.log as log
import atr.mail as mail
import atr.mapping as mapping
import atr.models.api as api
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.validation as validation
import atr.paths as paths
import atr.pgp as pgp
import atr.principal as principal
import atr.purl as purl
import atr.quota as quota
import atr.render as render
import atr.shared as shared
import atr.shared.catalog as catalog
import atr.shared.catalogue_diff as catalogue_diff
import atr.shared.catalogue_import as catalogue_import
import atr.shared.catalogue_rows as catalogue_rows
import atr.shared.uncatalogued as uncatalogued
import atr.storage as storage
import atr.strings as strings
import atr.svn as svn
import atr.svn.dist as dist
import atr.svn.dist_rules as dist_rules
import atr.tasks as tasks
import atr.template as template
import atr.util as util
import atr.validate as validate
import atr.web as web

ROUTES_MODULE: Final[Literal[True]] = True

_CATALOG_OVERWRITE_CONFIRMATION: Final = "OVERWRITE PMC CATALOG DATA"
_COMMITTEE_CHANGE_DAYS: Final = 365
# The most paths a rule change lists before it gives a count of the rest
_DIST_RULE_CHANGES_SHOWN: Final = 500
_EMBARGO_DENIAL_DAYS: Final = 30
_EMBARGO_DENIAL_LIMIT: Final = 250
_GIB: Final[int] = 1024 * 1024 * 1024
_MAXIMUM_PERMITTED_AGE_DAYS: Final = datetime.timedelta(days=90)

# Every table the data browser will show. This is the whole set on purpose - the
# _browsable_models_are_complete test fails if a new table=True model is added
# without landing here, so the browser can't silently fall behind the schema.
_BROWSABLE_MODELS: Final[tuple[type[sqlmodel.SQLModel], ...]] = (
    sql.ApprovalRequest,
    sql.Artifact,
    sql.BallotPaper,
    sql.Banner,
    sql.CheckResult,
    sql.CheckResultIgnore,
    sql.Committee,
    sql.CycleOverrides,
    sql.DistHeldRelease,
    sql.Distribution,
    sql.DistRule,
    sql.ExpectedDistribution,
    sql.GateConfig,
    sql.GateRequest,
    sql.KeyAttestable,
    sql.KeyLink,
    sql.LifecycleEvent,
    sql.MailingList,
    sql.Notification,
    sql.PersonalAccessToken,
    sql.Project,
    sql.ProjectCycle,
    sql.ProjectSecurityOptions,
    sql.PubSubFailure,
    sql.Quarantined,
    sql.Release,
    sql.ReleaseFileState,
    sql.ReleasePolicy,
    sql.Revision,
    sql.RevisionCounter,
    sql.SessionFormError,
    sql.SignatureHint,
    sql.SigningCertificate,
    sql.SigningKey,
    sql.SSHKey,
    sql.Task,
    sql.TextValue,
    sql.User,
    sql.UserSession,
    sql.VoteCounter,
    sql.VoteIdentification,
    sql.VoteInterpretation,
    sql.WorkflowJti,
    sql.WorkflowJwt,
    sql.WorkflowSSHKey,
    sql.WorkflowStatus,
)

# Columns holding a secret we mustn't dump in full. The browser shows a short
# prefix of each value and ellipsises the rest - enough to recognise the row,
# never enough to reuse the secret. Public hashes (content, commit, dedup) are
# left out on purpose, since they give nothing away.
_SENSITIVE_COLUMNS: Final[dict[str, frozenset[str]]] = {
    "PersonalAccessToken": frozenset({"token_hash"}),
    "Quarantined": frozenset({"token"}),
    "SessionFormError": frozenset({"sid_hash"}),
    "UserSession": frozenset({"sid_hash"}),
}

# How much of a redacted value we reveal before the ellipsis.
_REDACTION_VISIBLE_PREFIX: Final = 12

# Longest search term the data browser accepts.
_DATA_SEARCH_MAX_LENGTH: Final = 200


type BANNER_RESTORE = Literal["BANNER_RESTORE"]
type BANNER_SET = Literal["BANNER_SET"]
type BROWSE_AS = Literal["BROWSE_AS"]
type CATALOG_COMMITTEE_REBUILD = Literal["CATALOG_COMMITTEE_REBUILD"]
type CATALOG_SITE_REBUILD = Literal["CATALOG_SITE_REBUILD"]
type COMMITTEES_UPDATE = Literal["COMMITTEES_UPDATE"]
type LDAP = Literal["LDAP"]
type NOTIFY_PAT_OWNERS = Literal["NOTIFY_PAT_OWNERS"]
type PRESENTATIONS_VOTE_BYPASS = Literal["PRESENTATIONS_VOTE_BYPASS"]
type REVOKE_ALL_TOKENS = Literal["REVOKE_ALL_TOKENS"]
type REVOKE_SSH_KEYS = Literal["REVOKE_SSH_KEYS"]
type REVOKE_TOKENS = Literal["REVOKE_TOKENS"]
type ROTATE_JWT = Literal["ROTATE_JWT"]
type SYSTEM_TOKEN_CREATE = Literal["SYSTEM_TOKEN_CREATE"]
type SYSTEM_TOKEN_EDIT = Literal["SYSTEM_TOKEN_EDIT"]
type SYSTEM_TOKEN_REVOKE = Literal["SYSTEM_TOKEN_REVOKE"]
type SYSTEM_TOKEN_ROTATE = Literal["SYSTEM_TOKEN_ROTATE"]
type TEST_MESSAGE = Literal["TEST_MESSAGE"]


class AddDistRuleForm(form.Form):
    kind: sql.DistRuleKind = form.label("Kind", "What the rule does.", widget=form.Widget.SELECT)
    committee: str = form.label("Committee", "Leave blank for a rule that applies to every committee.", default="")
    subproject: str = form.label(
        "Subproject", "The remap's match subproject; blank matches a committee-level layout.", default=""
    )
    pattern: str = form.label(
        "Pattern", "The directory or token to match, for the bucket, excluded-part and suffix kinds.", default=""
    )
    target: str = form.label("Target", "The project key to remap to, for a project remap.", default="")
    note: str = form.label("Note", "Why the rule exists.", default="", widget=form.Widget.TEXTAREA)


class AddDistRuleConfirmForm(form.Form):
    # The add form's values, carried through the page that lists the paths the rule changes
    kind: sql.DistRuleKind = form.label("Kind", widget=form.Widget.HIDDEN)
    committee: str = form.label("Committee", default="", widget=form.Widget.HIDDEN)
    subproject: str = form.label("Subproject", default="", widget=form.Widget.HIDDEN)
    pattern: str = form.label("Pattern", default="", widget=form.Widget.HIDDEN)
    target: str = form.label("Target", default="", widget=form.Widget.HIDDEN)
    note: str = form.label("Note", default="", widget=form.Widget.HIDDEN)


class BrowseAsUserForm(form.Form):
    variant: BROWSE_AS = form.value(BROWSE_AS)
    uid: str = form.label("ASF UID", "Enter the ASF UID to browse as.")


class CatalogCommitteeRebuildForm(form.Form):
    variant: CATALOG_COMMITTEE_REBUILD = form.value(CATALOG_COMMITTEE_REBUILD)
    committee_key: safe.CommitteeKey = form.label("PMC", widget=form.Widget.SELECT)


class CatalogSiteRebuildForm(form.Form):
    variant: CATALOG_SITE_REBUILD = form.value(CATALOG_SITE_REBUILD)


class CertificateFinding(NamedTuple):
    kind: str
    fingerprint: str
    deleted: bool
    detail: str


class CommitteesUpdateForm(form.Form):
    variant: COMMITTEES_UPDATE = form.value(COMMITTEES_UPDATE)


@dataclasses.dataclass
class DataQuery(web.PageQuery):
    search: str | None = None


class DeleteReleaseConfirmForm(form.Form):
    confirm_delete: Literal["DELETE RELEASE PERMANENTLY"] = form.label(
        "Confirmation", "Type DELETE RELEASE PERMANENTLY to confirm."
    )


class DistRuleActionForm(form.Form):
    rule_id: form.Int = form.label("Rule ID", widget=form.Widget.HIDDEN)
    # Set by the page that lists the paths the action changes
    confirmed: bool = form.label("Confirmed", default=False, widget=form.Widget.HIDDEN)


class DistributionImportForm(form.Form):
    project_key: safe.ProjectKey = form.label("Project", widget=form.Widget.CUSTOM)
    group_id: str = form.label(
        "groupId",
        "End with * to include subgroups, for example org.apache.tomcat*.",
    )
    version: safe.VersionKey = form.label(
        "Version", "A version already on repository.apache.org, usually the latest release."
    )


class DistributionImportApplyForm(form.Form):
    project_key: safe.ProjectKey = form.label("Project", widget=form.Widget.HIDDEN)
    purls: form.StrList = form.label("Packages", required=True)


class EditBannerForm(form.Form):
    variant: BANNER_SET = form.value(BANNER_SET)
    banner_markdown: str = form.label(
        "Banner Markdown",
        "Markdown for the banner shown on every page. Raw HTML is stripped. Leave empty for no banner.",
        default="",
        widget=form.Widget.TEXTAREA,
        max_length=4096,
    )
    banner_level: form.Enum[sql.BannerLevel] = form.label(
        "Banner level",
        "How the banner looks: info is blue, neutral is grey, success is green, warning is amber, and danger is red.",
        widget=form.Widget.SELECT,
    )


class KeyOwnerFinding(NamedTuple):
    kind: str
    fingerprint: str
    stored: str | None
    detected: str | None
    uids: list[str]


class LdapLookupForm(form.Form):
    variant: LDAP = form.value(LDAP)
    uid: str = form.label("ASF UID (optional)", "Enter ASF UID, e.g. johnsmith, or * for all")
    email: form.OptionalEmail = form.label(
        "Email address (optional)", "Enter email address, e.g. user@example.org", widget=form.Widget.EMAIL
    )


class NotifyPATOwnersForm(form.Form):
    variant: NOTIFY_PAT_OWNERS = form.value(NOTIFY_PAT_OWNERS)
    revocation_id: str = form.label("Revocation", widget=form.Widget.HIDDEN)
    subject: str = form.label("Subject", default="ATR user PATs revoked", required=True)
    body: str = form.label("Message", widget=form.Widget.TEXTAREA, required=True)

    @pydantic.field_validator("subject", "body")
    @classmethod
    def validate_content(cls, value: str) -> str:
        if not value:
            raise ValueError("Must not be empty")
        if "\x00" in value:
            raise ValueError("Must not contain null bytes")
        return value

    @pydantic.field_validator("subject")
    @classmethod
    def validate_subject(cls, value: str) -> str:
        if ("\r" in value) or ("\n" in value):
            raise ValueError("Subject must be a single line")
        return value


class PresentationsVoteBypassForm(form.Form):
    variant: PRESENTATIONS_VOTE_BYPASS = form.value(PRESENTATIONS_VOTE_BYPASS)
    enabled: form.Bool = form.label(
        "Allow presentations vote shortcuts",
        "Allow release managers to resolve tooling-presentations votes early or without enough ATR ballots. "
        "Resets to off when the web application restarts or reloads.",
        default=False,
    )


class QuotaLimitsForm(form.Form):
    project_key: safe.ProjectKey = form.label("Project", widget=form.Widget.HIDDEN)
    project_gib: form.Int = form.label(
        "Project size in progress (GiB)",
        "The most that the project's releases in progress may hold between them, counting every revision.",
    )
    project_releases: form.Int = form.label(
        "Releases in progress", "The most releases that the project may have in progress at once."
    )
    release_gib: form.Int = form.label("Release size (GiB)", "The most that the files of one release may come to.")
    release_files: form.Int = form.label("Files in a release", "The most files that one release may have.")

    @pydantic.field_validator("project_gib", "project_releases", "release_gib", "release_files")
    @classmethod
    def validate_limit(cls, value: int) -> int:
        if value < 1:
            raise ValueError("Must be at least 1")
        return value


class QuotaUsageRow(NamedTuple):
    closest: float
    name: str
    project_key: str
    is_overridden: bool
    cells: list[htpy.Element]


@dataclasses.dataclass
class QuotasQuery:
    project: str = ""


class ReleaseAgeRow(NamedTuple):
    release: sql.Release
    age_label: str
    age_bold: bool
    inactive_label: str
    inactive_bold: bool


@dataclasses.dataclass
class SessionsQuery(web.PageQuery):
    limit: int = 250
    revocation_id: str | None = None
    # Query parsing leaves optional fields as raw strings, so the system
    # tokens tab compares this against str(token.id)
    edit: str | None = None
    revoke: str | None = None
    rotate: str | None = None


class RestoreBannerForm(form.Form):
    variant: BANNER_RESTORE = form.value(BANNER_RESTORE)
    banner_id: form.Int = form.label("Banner ID", widget=form.Widget.HIDDEN)


class RevokeAllTokensForm(form.Form):
    variant: REVOKE_ALL_TOKENS = form.value(REVOKE_ALL_TOKENS)
    confirm_revoke: Literal["REVOKE ALL USER PATS"] = form.label(
        "Confirmation", "Type REVOKE ALL USER PATS to confirm."
    )


class RevokeUserTokensForm(form.Form):
    variant: REVOKE_TOKENS = form.value(REVOKE_TOKENS)
    asf_uid: str = form.label("ASF UID", "Enter the ASF UID whose tokens should be revoked.")
    confirm_revoke: Literal["REVOKE USER TOKENS INCLUDING SYSTEM PATS"] = form.label(
        "Confirmation", "Type REVOKE USER TOKENS INCLUDING SYSTEM PATS to confirm."
    )


class RevokeUserSSHKeysForm(form.Form):
    variant: REVOKE_SSH_KEYS = form.value(REVOKE_SSH_KEYS)
    asf_uid: str = form.label("ASF UID", "Enter the ASF UID whose SSH keys should be revoked.")
    confirm_revoke: Literal["REVOKE"] = form.label("Confirmation", "Type REVOKE to confirm.")


class RotateJwtKeyForm(form.Form):
    variant: ROTATE_JWT = form.value(ROTATE_JWT)
    confirm_rotate: Literal["ROTATE EVERY JWT KEY"] = form.label(
        "Confirmation", "Type ROTATE EVERY JWT KEY to confirm."
    )


class SendTestMessageForm(form.Form):
    variant: TEST_MESSAGE = form.value(TEST_MESSAGE)


class UncataloguedFileForm(form.Form):
    area: str = form.label("Dist area", widget=form.Widget.HIDDEN)
    subproject: str = form.label("Name", default="", widget=form.Widget.HIDDEN)
    project_key: str = form.label("Project", "An existing project's key, or empty for a new project.", default="")
    display_name: str = form.label("New project name", "Used only when no existing project is chosen.", default="")


class UpdateKeysForm(form.Form):
    confirm_update: Literal["UPDATE ALL KEYS"] = form.label("Confirmation", "Type UPDATE ALL KEYS to confirm.")


class ValidateJwtForm(form.Form):
    token: str = form.label("JWT", "Paste the JWT to validate.", widget=form.Widget.TEXTAREA)

    @pydantic.field_validator("token")
    @classmethod
    def validate_token(cls, value: str) -> str:
        token = value.strip()
        if token == "":
            raise ValueError("JWT is required")
        return token


_ALLOWED_IPS_DOCUMENTATION: Final[str] = (
    "Optional IP addresses or CIDRs the token may be exchanged from, separated by commas. "
    "Leave blank for no restriction."
)


class CreateSystemTokenForm(form.Form):
    variant: SYSTEM_TOKEN_CREATE = form.value(SYSTEM_TOKEN_CREATE)
    label: str = form.label("Label", "A name to identify this system token.")
    allowed_ip: str = form.label("Allowed IPs", _ALLOWED_IPS_DOCUMENTATION, default="")

    @pydantic.field_validator("label", mode="after")
    @classmethod
    def validate_label(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Label is required")
        if len(value) > 100:
            raise ValueError("Label must be 100 characters or less")
        return value

    @pydantic.field_validator("allowed_ip", mode="after")
    @classmethod
    def validate_allowed_ip(cls, value: str) -> str:
        return _validate_allowed_ips(value)


class EditSystemTokenForm(form.Form):
    variant: SYSTEM_TOKEN_EDIT = form.value(SYSTEM_TOKEN_EDIT)
    token_id: form.Int = form.label("Token ID", widget=form.Widget.HIDDEN)
    allowed_ip: str = form.label("Allowed IPs", _ALLOWED_IPS_DOCUMENTATION, default="")
    confirm_edit: Literal["EDIT SYSTEM TOKEN IP ADDRESSES"] = form.label(
        "Confirmation", "Type EDIT SYSTEM TOKEN IP ADDRESSES to confirm."
    )

    @pydantic.field_validator("allowed_ip", mode="after")
    @classmethod
    def validate_allowed_ip(cls, value: str) -> str:
        return _validate_allowed_ips(value)


class RevokeSystemTokenForm(form.Form):
    variant: SYSTEM_TOKEN_REVOKE = form.value(SYSTEM_TOKEN_REVOKE)
    token_id: form.Int = form.label("Token ID", widget=form.Widget.HIDDEN)
    confirm_revoke: Literal["REVOKE SYSTEM TOKEN"] = form.label("Confirmation", "Type REVOKE SYSTEM TOKEN to confirm.")


class RotateSystemTokenForm(form.Form):
    variant: SYSTEM_TOKEN_ROTATE = form.value(SYSTEM_TOKEN_ROTATE)
    token_id: form.Int = form.label("Token ID", widget=form.Widget.HIDDEN)
    confirm_rotate: Literal["ROTATE SYSTEM TOKEN"] = form.label("Confirmation", "Type ROTATE SYSTEM TOKEN to confirm.")


@dataclasses.dataclass(frozen=True)
class _SystemTokenSecret:
    plaintext: str
    token_hash: str
    created: datetime.datetime
    expires: datetime.datetime

    @classmethod
    def create(cls) -> Self:
        plaintext = noisysecrets.create(shared.tokens.PAT_NOISY_SECRET_DOMAIN).decode("ascii")
        created = datetime.datetime.now(datetime.UTC)
        return cls(
            plaintext=plaintext,
            token_hash=hashlib.sha3_256(plaintext.encode()).hexdigest(),
            created=created,
            expires=created + datetime.timedelta(days=shared.tokens.PAT_EXPIRY_DAYS),
        )

    async def flash(self, heading: str, label: str) -> None:
        await web.flash_success(
            htm.p[
                htm.strong[heading],
                " (",
                htm.code[label],
                "): ",
                htm.code(".bg-light.border.rounded.px-1.text-break")[self.plaintext],
            ],
            htm.p(".mb-0")["Copy it now - it will not be shown again."],
        )


@dataclasses.dataclass
class SystemQuery:
    tab: str = "banner"
    minutes: int = 60


type ROSTER_SET = Literal["ROSTER_SET"]
type ROSTER_REMOVE = Literal["ROSTER_REMOVE"]
type ROSTER_RESET = Literal["ROSTER_RESET"]


class TestRosterSetForm(form.Form):
    variant: ROSTER_SET = form.value(ROSTER_SET)
    uid: safe.AsfUid = form.label("ASF UID", "The person to add or update.")
    fullname: str = form.label("Full name", "Leave blank to keep any existing name.", default="")
    pmc: form.Bool = form.label("PMC member", default=False)


class TestRosterRemoveForm(form.Form):
    variant: ROSTER_REMOVE = form.value(ROSTER_REMOVE)
    uid: safe.AsfUid = form.label("ASF UID", widget=form.Widget.SELECT)


class TestRosterResetForm(form.Form):
    variant: ROSTER_RESET = form.value(ROSTER_RESET)
    confirm_reset: Literal["RESET"] = form.label("Confirmation", "Type RESET to confirm.")


type CatalogForm = Annotated[
    CommitteesUpdateForm | CatalogSiteRebuildForm | CatalogCommitteeRebuildForm, form.DISCRIMINATOR
]


type SystemForm = Annotated[
    EditBannerForm | PresentationsVoteBypassForm | RestoreBannerForm | SendTestMessageForm, form.DISCRIMINATOR
]


type TestRosterForm = Annotated[TestRosterSetForm | TestRosterRemoveForm | TestRosterResetForm, form.DISCRIMINATOR]


type UsersForm = Annotated[
    BrowseAsUserForm
    | LdapLookupForm
    | NotifyPATOwnersForm
    | RevokeUserTokensForm
    | RevokeAllTokensForm
    | RevokeUserSSHKeysForm
    | RotateJwtKeyForm
    | CreateSystemTokenForm
    | EditSystemTokenForm
    | RevokeSystemTokenForm
    | RotateSystemTokenForm,
    form.DISCRIMINATOR,
]


def _banner_history_table(restore_rows: list[tuple[sql.Banner, htm.Element]]) -> htpy.Element:
    return htpy.table(".table")[
        htpy.thead[
            htpy.tr[
                htpy.th["Set at"],
                htpy.th["Set by"],
                htpy.th["Level"],
                htpy.th["Markdown"],
                htpy.th["Actions"],
            ]
        ],
        htpy.tbody[
            [
                htpy.tr[
                    htpy.td[util.format_datetime(row.set_at)],
                    htpy.td[row.asf_uid],
                    htpy.td[row.level.value],
                    htpy.td[htpy.code(".text-break")[row.markdown]],
                    htpy.td[restore_form],
                ]
                for row, restore_form in restore_rows
            ]
        ],
    ]


@admin.typed
async def catalog_get(_session: web.Committer, _catalog: Literal["catalog"], query_args: web.PageQuery) -> str:
    """
    URL: GET /catalog

    Pick a committee to correct.
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    tab = quart.request.args.get("tab", "update-committees")
    release_filter = quart.request.args.get("q", "").strip()
    return await _catalog_page(tab, query_args, release_filter)


@admin.typed
async def catalog_post(
    session: web.Committer, _catalog: Literal["catalog"], catalog_form: CatalogForm
) -> web.WerkzeugResponse:
    match catalog_form:
        case CommitteesUpdateForm():
            return await _catalog_committees_update(session)
        case CatalogSiteRebuildForm():
            return await _catalog_site_rebuild(session)
        case CatalogCommitteeRebuildForm():
            return await _catalog_committee_rebuild(session, catalog_form.committee_key)


@admin.typed
async def catalog_dump_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    _dump: Literal["dump"],
) -> web.QuartResponse:
    """
    URL: GET /catalog/dump

    Dump every active committee and its projects as YAML: each committee's key
    and name, and for each project its key, name and status. Projects are
    listed whatever their own status.
    """
    async with db.session() as data:
        committees = await data.committee(is_archived=False, _projects=True).order_by(sql.Committee.key).all()

    contents = {
        "committees": [
            {
                "key": committee.key,
                "name": committee.name,
                "projects": [
                    {"key": project.key, "name": project.name, "status": str(project.status)}
                    for project in sorted(committee.projects, key=lambda project: project.key)
                ],
            }
            for committee in committees
        ]
    }

    dump = yaml.safe_dump(contents, sort_keys=False, allow_unicode=True)
    headers = {"Content-Disposition": 'attachment; filename="catalog.yaml"'}
    return quart.Response(dump, mimetype="application/yaml", headers=headers)


class CatalogReviewedForm(form.Form):
    reviewed: form.Bool = form.label(
        "The PMC has reviewed this catalogue",
        "Tick once the PMC has been through the projects and releases we seeded for them."
        " Until it is ticked, the catalogue tells readers that the information is unreviewed",
        default=False,
    )


class CommitteeArchiveForm(form.Form):
    archived: form.OptionalDate = form.label(
        "Retirement date",
        "The date the PMC retired, if known. The metadata sync sets retirement automatically"
        " from the ASF retirement records, and clears it again for any committee still listed"
        " in a current ASF source, so this override is only for committees those records miss.",
    )


@admin.typed
async def catalog_committee_get(
    _session: web.Committer, _catalog: Literal["catalog"], committee_key: safe.CommitteeKey
) -> str:
    """
    URL: GET /catalog/<committee_key>

    List a committee's projects with their release and artifact counts.
    """
    async with db.session() as data:
        committee = await data.committee(key=str(committee_key)).demand(
            exceptions.NotFound(f"Committee '{committee_key}' not found.")
        )
        projects = await data.project(committee_key=str(committee_key), _releases=True).order_by(sql.Project.key).all()
        artifact_counts = await _catalog_artifact_counts(data, [str(project.key) for project in projects])
        summaries = [
            (project, len(project.releases_including_embargoed), artifact_counts.get(str(project.key), 0))
            for project in projects
        ]

    rows = []
    for project, release_count, artifact_count in summaries:
        status_action = await _catalog_status_action(committee, project)
        rows.append((project, release_count, artifact_count, status_action))

    table = htpy.table(".table")[
        htpy.thead[
            htpy.tr[
                htpy.th["Project"],
                htpy.th["Status"],
                htpy.th["Releases"],
                htpy.th["Artifacts"],
                htpy.th["Actions"],
            ]
        ],
        htpy.tbody[
            [
                htpy.tr[
                    htpy.td[htpy.strong[project.key]],
                    htpy.td[project.status.value, _catalog_retired_badge(committee, project)],
                    htpy.td[str(release_count)],
                    htpy.td[str(artifact_count)],
                    htpy.td[
                        htpy.a(
                            ".btn.btn-sm.btn-outline-secondary.me-1",
                            href=f"/admin/catalog/{committee_key}/project/{project.key}",
                        )["Releases"],
                        htpy.a(
                            ".btn.btn-sm.btn-outline-secondary.me-1",
                            href=f"/admin/catalog/{committee_key}/rename/{project.key}",
                        )["Rename"],
                        htpy.a(
                            ".btn.btn-sm.btn-outline-secondary.me-1",
                            href=f"/admin/catalog/{committee_key}/move/{project.key}",
                        )["Move"],
                        status_action,
                        htpy.a(
                            ".btn.btn-sm.btn-outline-danger",
                            href=f"/admin/catalog/{committee_key}/remove/{project.key}",
                        )["Delete or merge"],
                    ],
                ]
                for project, release_count, artifact_count, status_action in rows
            ]
        ],
    ]
    if committee.catalog_reviewed:
        # Reviewed is set-once, so there is nothing left to submit - just say so.
        reviewed_control: htm.Element = htpy.div(".alert.alert-success")[
            "The PMC has reviewed this catalogue. This cannot be undone."
        ]
    else:
        reviewed_control = await form.render(
            model_cls=CatalogReviewedForm,
            action=f"/admin/catalog/{committee_key}/reviewed",
            submit_label="Mark as reviewed",
            confirm="Marking this catalogue as reviewed cannot be undone. Continue?",
        )
    if committee.is_archived:
        retired_text = "This committee is retired"
        if committee.archived is not None:
            retired_text += f", dated {committee.archived.date().isoformat()}"
        retirement_control: htm.Element = htpy.div[
            htpy.div(".alert.alert-secondary")[retired_text + "."],
            await form.render(
                model_cls=form.Empty,
                action=f"/admin/catalog/{committee_key}/committee/restore",
                submit_label="Restore committee",
                empty=True,
            ),
        ]
    else:
        retirement_control = await form.render(
            model_cls=CommitteeArchiveForm,
            action=f"/admin/catalog/{committee_key}/committee/archive",
            submit_label="Retire committee",
        )
    return await template.render(
        "catalog-committee.html",
        committee_key=str(committee_key),
        projects=table,
        reviewed_form=reviewed_control,
        retirement_form=retirement_control,
    )


@admin.typed
async def catalog_reviewed_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _reviewed: Literal["reviewed"],
    reviewed_form: CatalogReviewedForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/reviewed

    Record that the PMC has reviewed the catalogue seeded for them. This is one-way,
    so we only act on a ticked box - an unticked submit leaves things as they were.
    """
    if reviewed_form.reviewed:
        async with storage.write(session) as write:
            waca = write.as_committee_admin(str(committee_key))
            await waca.committee.catalog_reviewed_mark()
    return await session.redirect(catalog_committee_get, committee_key=str(committee_key))


@admin.typed
async def catalog_committee_archive_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _committee: Literal["committee"],
    _archive: Literal["archive"],
    archive_form: CommitteeArchiveForm,
) -> web.WerkzeugResponse:
    archived = None
    if archive_form.archived is not None:
        archived = datetime.datetime(
            archive_form.archived.year,
            archive_form.archived.month,
            archive_form.archived.day,
            tzinfo=datetime.UTC,
        )
    async with storage.write(session) as write:
        waca = write.as_committee_admin(str(committee_key))
        await waca.committee.archive(archived)
    return await session.redirect(catalog_committee_get, committee_key=str(committee_key))


@admin.typed
async def catalog_committee_restore_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _committee: Literal["committee"],
    _restore: Literal["restore"],
    _restore_form: form.Empty,
) -> web.WerkzeugResponse:
    async with storage.write(session) as write:
        waca = write.as_committee_admin(str(committee_key))
        await waca.committee.restore()
    return await session.redirect(catalog_committee_get, committee_key=str(committee_key))


def _catalog_select(name: str, options: list[tuple[str, str]], placeholder: str) -> htpy.Element:
    return htpy.select(".form-select", name=name)[
        htpy.option(value="", disabled=True, selected=True)[placeholder],
        [htpy.option(value=value)[label] for value, label in options],
    ]


async def _catalog_artifact_counts(data: db.Session, project_keys: list[str]) -> dict[str, int]:
    if not project_keys:
        return {}
    via = sql.validate_instrumented_attribute
    result = await data.execute(
        sqlmodel.select(via(sql.Artifact.project_key), sqlalchemy.func.count())
        .where(via(sql.Artifact.project_key).in_(project_keys))
        .group_by(via(sql.Artifact.project_key))
    )
    return {row[0]: int(row[1]) for row in result.all()}


async def _catalog_release_key_counts(
    data: db.Session, model: type[sqlmodel.SQLModel], attr: str, release_keys: list[str]
) -> dict[str, int]:
    if not release_keys:
        return {}
    via = sql.validate_instrumented_attribute
    column = via(getattr(model, attr))
    result = await data.execute(
        sqlmodel.select(column, sqlalchemy.func.count()).where(column.in_(release_keys)).group_by(column)
    )
    return {row[0]: int(row[1]) for row in result.all()}


class CatalogMoveForm(form.Form):
    destination: str = form.label(
        "Destination committee", "The committee to move this project to.", widget=form.Widget.CUSTOM
    )


@admin.typed
async def catalog_move_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _move: Literal["move"],
    project_key: safe.ProjectKey,
) -> str:
    """
    URL: GET /catalog/<committee_key>/move/<project_key>

    Confirm moving a project to another committee.
    """
    async with db.session() as data:
        committees = await data.committee().order_by(sql.Committee.key).all()
    destinations = [c for c in committees if str(c.key) != str(committee_key)]
    rendered_form = await form.render(
        model_cls=CatalogMoveForm,
        submit_label="Move project",
        submit_classes="btn-primary",
        custom={
            "destination": _catalog_select(
                "destination",
                [(str(c.key), c.name or str(c.key)) for c in destinations],
                "Choose a committee",
            )
        },
    )
    intro = htpy.div[
        htpy.p[f"Move {project_key} out of {committee_key} and into another committee."],
        htpy.p(".text-muted")["Moving across a podling boundary changes the incubating badge."],
    ]
    return await template.render(
        "catalog-confirm.html",
        heading=f"Move {project_key}",
        committee_key=str(committee_key),
        intro=intro,
        form=rendered_form,
    )


@admin.typed
async def catalog_move_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _move: Literal["move"],
    project_key: safe.ProjectKey,
    move_form: CatalogMoveForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/move/<project_key>

    Apply the move.
    """
    raw = move_form.destination.strip()
    if not raw:
        raise exceptions.BadRequest("Choose a destination committee.")
    try:
        destination = safe.CommitteeKey(raw)
    except ValueError as error:
        raise exceptions.BadRequest(f"Invalid committee key: {error}") from error
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.move_project(project_key, destination)
    return await session.redirect(catalog_committee_get, committee_key=str(committee_key))


class CatalogRenameForm(form.Form):
    new_key: str = form.label("New project key", "The corrected project key, e.g. hbase-connectors.")
    new_name: str = form.label("New display name (optional)", "Leave blank to keep the current name.")


@admin.typed
async def catalog_rename_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _rename: Literal["rename"],
    project_key: safe.ProjectKey,
) -> str:
    """
    URL: GET /catalog/<committee_key>/rename/<project_key>

    Confirm renaming or retargeting a project.
    """
    rendered_form = await form.render(
        model_cls=CatalogRenameForm,
        submit_label="Rename project",
        submit_classes="btn-primary",
    )
    intro = htpy.div[htpy.p[f"Rename {project_key}. Every release, artifact, and lifecycle event moves with it."],]
    return await template.render(
        "catalog-confirm.html",
        heading=f"Rename {project_key}",
        committee_key=str(committee_key),
        intro=intro,
        form=rendered_form,
    )


@admin.typed
async def catalog_rename_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _rename: Literal["rename"],
    project_key: safe.ProjectKey,
    rename_form: CatalogRenameForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/rename/<project_key>

    Apply the rename.
    """
    raw = rename_form.new_key.strip()
    if not raw:
        raise exceptions.BadRequest("Enter a new project key.")
    try:
        new_key = safe.ProjectKey(raw)
    except ValueError as error:
        raise exceptions.BadRequest(f"Invalid project key: {error}") from error
    new_name = rename_form.new_name.strip() or None
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.rename_project(project_key, new_key, new_name)
    return await session.redirect(catalog_committee_get, committee_key=str(committee_key))


class CatalogRemoveForm(form.Form):
    disposition: Literal["delete", "rehome"] = form.label(
        "What happens to this project's releases and artifacts",
        "Delete them, or rehome them into another project.",
    )
    rehome_target: str = form.label(
        "Rehome target (only for rehome)", "The project to merge into.", widget=form.Widget.CUSTOM, default=""
    )
    confirm_remove: Literal["DELETE PROJECT", "MERGE PROJECT"] = form.label(
        "Confirmation",
        "Type DELETE PROJECT to delete, or MERGE PROJECT to rehome.",
        widget=form.Widget.TEXT,
    )

    @pydantic.model_validator(mode="after")
    def validate_confirm_remove(self) -> CatalogRemoveForm:
        expected = "DELETE PROJECT" if (self.disposition == "delete") else "MERGE PROJECT"
        if self.confirm_remove != expected:
            raise ValueError(f"Type {expected} to confirm this {self.disposition}", "confirm_remove")
        return self


@admin.typed
async def catalog_remove_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _remove: Literal["remove"],
    project_key: safe.ProjectKey,
) -> str:
    """
    URL: GET /catalog/<committee_key>/remove/<project_key>

    Confirm deleting a project or rehoming its contents into another project.
    """
    async with db.session() as data:
        projects = await data.project(committee_key=str(committee_key)).order_by(sql.Project.key).all()
    targets = [p for p in projects if str(p.key) != str(project_key)]
    rendered_form = await form.render(
        model_cls=CatalogRemoveForm,
        submit_label="Apply",
        submit_classes="btn-danger",
        custom={
            "rehome_target": _catalog_select(
                "rehome_target",
                [(str(p.key), p.name or str(p.key)) for p in targets],
                "Choose a project",
            )
        },
    )
    intro = htpy.div[
        htpy.p[f"Remove {project_key}. Choose whether to delete its releases and artifacts or merge them elsewhere."],
        htpy.p(".text-muted")["A rehome halts if any release version or artifact already exists on the target."],
    ]
    return await template.render(
        "catalog-confirm.html",
        heading=f"Delete or merge {project_key}",
        committee_key=str(committee_key),
        intro=intro,
        form=rendered_form,
    )


@admin.typed
async def catalog_remove_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _remove: Literal["remove"],
    project_key: safe.ProjectKey,
    remove_form: CatalogRemoveForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/remove/<project_key>

    Apply the delete or the rehome.
    """
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        if remove_form.disposition == "rehome":
            target = remove_form.rehome_target.strip()
            if not target:
                raise exceptions.BadRequest("A rehome needs a target project key.")
            await wafa.catalogue.rehome_project(project_key, safe.ProjectKey(target))
        else:
            await wafa.catalogue.delete_project(project_key)
    return await session.redirect(catalog_committee_get, committee_key=str(committee_key))


@admin.typed
async def catalog_archive_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _archive: Literal["archive"],
    project_key: safe.ProjectKey,
    _archive_form: form.Empty,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/archive/<project_key>

    Archive a catalogued project, keeping its releases and artifacts in place.
    """
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.archive_project(project_key)
    return await session.redirect(catalog_committee_get, committee_key=str(committee_key))


@admin.typed
async def catalog_restore_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _restore: Literal["restore"],
    project_key: safe.ProjectKey,
    _restore_form: form.Empty,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/restore/<project_key>

    Bring an archived project, dormant or retired, back to active.
    """
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.restore_project(project_key)
    return await session.redirect(catalog_committee_get, committee_key=str(committee_key))


def _catalog_projects_retired(committee: sql.Committee) -> bool:
    # A retired podling's projects are retired as well as those in the Attic
    return committee.is_archived or committee.in_attic


def _catalog_retired_badge(committee: sql.Committee, project: sql.Project) -> htpy.Element | None:
    # An active project under a committee whose projects are retired is out of step, most
    # likely restored by an admin, so it's marked where it can't be missed
    if not (project.is_active and _catalog_projects_retired(committee)):
        return None
    return htpy.span(".badge.text-bg-danger.ms-2")[f"Active, though {_catalog_retired_reason(committee)}"]


def _catalog_retired_reason(committee: sql.Committee) -> str:
    # Why a committee's projects are retired, worded to follow "even though" or "though"
    if committee.key == "attic":
        return "it belongs to the Attic"
    if committee.is_podling:
        return "its podling has retired"
    return "its committee has been dissolved"


async def _catalog_status_action(committee: sql.Committee, project: sql.Project) -> htm.Element | None:
    # A live project can be archived, and an archived one brought back. Both are one-way status
    # flips, so we render them as small POST buttons rather than a whole confirmation page.
    # A standing project is neither, so it gets no button
    if project.is_active:
        outcome = (
            f"is marked retired, since {_catalog_retired_reason(committee)}"
            if _catalog_projects_retired(committee)
            else "is marked dormant, so its PMC can unarchive it"
        )
        return await form.render(
            model_cls=form.Empty,
            action=f"/admin/catalog/{committee.key}/archive/{project.key}",
            form_classes=".d-inline",
            submit_classes="btn-sm btn-outline-warning me-1",
            submit_label="Archive",
            confirm=f"Archive {project.key}? It stays catalogued and {outcome}.",
            empty=True,
        )
    if not project.is_archived:
        return None
    confirm = f"Restore {project.key} to active?"
    if _catalog_projects_retired(committee):
        confirm = f"Restore {project.key} to active, even though {_catalog_retired_reason(committee)}?"
    return await form.render(
        model_cls=form.Empty,
        action=f"/admin/catalog/{committee.key}/restore/{project.key}",
        form_classes=".d-inline",
        submit_classes="btn-sm btn-outline-secondary me-1",
        submit_label="Restore",
        confirm=confirm,
        empty=True,
    )


@admin.typed
async def catalog_project_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
) -> str:
    """
    URL: GET /catalog/<committee_key>/project/<project_key>

    List a project's releases and offer to move the catalogued ones elsewhere.
    """
    async with db.session() as data:
        await data.project(key=str(project_key)).demand(exceptions.NotFound(f"Project '{project_key}' not found."))
        unsorted = await data.release(project_key=str(project_key)).all()
        releases = sorted(unsorted, key=lambda r: (r.released or r.created, r.version), reverse=True)
        release_keys = [str(release.key) for release in releases]
        artifact_counts = await _catalog_release_key_counts(data, sql.Artifact, "release_key", release_keys)
        revision_counts = await _catalog_release_key_counts(data, sql.Revision, "release_key", release_keys)

    rows = []
    for release in releases:
        status_action = await _catalog_release_status_action(str(committee_key), str(project_key), release)
        rows.append((release, status_action))

    table = htpy.table(".table")[
        htpy.thead[
            htpy.tr[
                htpy.th["Version"],
                htpy.th["Phase"],
                htpy.th["Status"],
                htpy.th["Released"],
                htpy.th["Artifacts"],
                htpy.th["Managed"],
                htpy.th["Actions"],
            ]
        ],
        htpy.tbody[
            [
                htpy.tr[
                    htpy.td[htpy.strong[release.version]],
                    htpy.td[release.phase.value],
                    htpy.td["archived" if release.is_archived else "active"],
                    htpy.td[release.released.date().isoformat() if (release.released is not None) else "-"],
                    htpy.td[str(artifact_counts.get(str(release.key), 0))],
                    htpy.td["Yes" if (revision_counts.get(str(release.key), 0) > 0) else "No"],
                    htpy.td[
                        _catalog_release_artifacts_action(str(committee_key), str(project_key), release.version),
                        _catalog_release_date_action(str(committee_key), str(project_key), release),
                        _catalog_release_move_action(
                            str(committee_key),
                            str(project_key),
                            release.version,
                            managed=revision_counts.get(str(release.key), 0) > 0,
                        ),
                        status_action,
                    ],
                ]
                for release, status_action in rows
            ]
        ],
    ]
    return await template.render(
        "catalog-project.html",
        committee_key=str(committee_key),
        project_key=str(project_key),
        releases=table,
    )


def _catalog_release_date_action(committee_key: str, project_key: str, release: sql.Release) -> htpy.Element:
    # Only a released release has a release date, so anything earlier in the workflow is greyed out
    if release.phase != sql.ReleasePhase.RELEASE:
        return htpy.span(".btn.btn-sm.btn-outline-secondary.me-1.disabled", title="not yet released")["Set date"]
    return htpy.a(
        ".btn.btn-sm.btn-outline-secondary.me-1",
        href=f"/admin/catalog/{committee_key}/project/{project_key}/release/{release.version}/date",
    )["Set date"]


def _catalog_release_move_action(committee_key: str, project_key: str, version: str, managed: bool) -> htpy.Element:
    # A managed release keeps its files under the workflow, so its move is greyed out
    if managed:
        return htpy.span(".btn.btn-sm.btn-outline-secondary.me-1.disabled", title="has workflow files")["Move"]
    return htpy.a(
        ".btn.btn-sm.btn-outline-secondary.me-1",
        href=f"/admin/catalog/{committee_key}/project/{project_key}/release/{version}/move",
    )["Move"]


async def _catalog_release_status_action(committee_key: str, project_key: str, release: sql.Release) -> htm.Element:
    # A current release can be archived, and an archived one brought back. Both are one-way
    # flag flips, so we render them as small POST buttons rather than a whole confirmation page
    base = f"/admin/catalog/{committee_key}/project/{project_key}/release/{release.version}"
    if release.is_archived:
        # A tracked source removed the release's files, so restore can't just flip the flag -
        # only a legacy archival (null source) can be brought back.
        if release.archive_source is not None:
            return htpy.span(
                ".btn.btn-sm.btn-outline-secondary.me-1.disabled",
                title="Its files have left the distribution area - republish to restore it",
            )["Restore"]
        return await form.render(
            model_cls=form.Empty,
            action=f"{base}/restore",
            form_classes=".d-inline",
            submit_classes="btn-sm btn-outline-secondary me-1",
            submit_label="Restore",
            confirm=f"Restore {release.version} to current? Files will not be modified.",
            empty=True,
        )
    return htpy.a(".btn.btn-sm.btn-outline-danger.me-1", href=f"{base}/archive")["Archive"]


_CATALOG_HEAD_TIMEOUT: Final[int] = 15


class CatalogArtifactMoveForm(form.Form):
    artifact_path: str = form.label("Artifact", widget=form.Widget.HIDDEN)
    target_project: str = form.label(
        "Destination project", "The project this file really belongs to.", widget=form.Widget.CUSTOM, default=""
    )


class CatalogArtifactRelocateForm(form.Form):
    artifact_path: str = form.label("Artifact", widget=form.Widget.HIDDEN)
    directory: str = form.label(
        "Directory",
        "The directory under the dist root the files live in, like maven/plugins. Empty means the dist root.",
        default="",
    )
    force: form.Bool = form.label("Save anyway", "Relocate even if nothing answers at the new location.", default=False)


class CatalogArtifactRemoveForm(form.Form):
    artifact_path: str = form.label("Artifact", widget=form.Widget.HIDDEN)


class CatalogDistMoveForm(form.Form):
    directory: str = form.label(
        "New directory", "The directory under the dist root the files move to, like tomcat/tomcat-10/v10.1.62."
    )
    scope: Literal["Whole directory", "Recorded files"] = form.label(
        "What moves",
        "The whole directory takes everything in it, and needs the new directory not to exist yet. Recorded"
        " files takes only the files ATR has rows for, into a directory that may already exist, and removes"
        " the old directory if that leaves it empty.",
        widget=form.Widget.RADIO,
        default="Whole directory",
    )


@dataclasses.dataclass
class CatalogArtifactArgs:
    path: str = ""


@admin.typed
async def catalog_release_artifact_move_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _artifact: Literal["artifact"],
    _move: Literal["move"],
    query_args: CatalogArtifactArgs,
) -> str:
    """
    URL: GET /catalog/<committee_key>/project/<project_key>/release/<version_key>/artifact/move

    Confirm re-filing one artifact row under another project at the same version.
    """
    return await _catalog_artifact_move_page(committee_key, project_key, version_key, query_args.path)


@admin.typed
async def catalog_release_artifact_move_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _artifact: Literal["artifact"],
    _move: Literal["move"],
    move_form: CatalogArtifactMoveForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/project/<project_key>/release/<version_key>/artifact/move

    Apply the move, creating the release under the target when that version isn't catalogued there yet.
    """
    raw = move_form.target_project.strip()
    if not raw:
        raise exceptions.BadRequest("Choose a destination project.")
    try:
        target = safe.ProjectKey(raw)
    except ValueError as error:
        raise exceptions.BadRequest(f"Invalid project key: {error}") from error
    release, row = await _catalog_artifact_row(project_key, version_key, move_form.artifact_path)
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        moved = await wafa.catalogue.move_artifact(release.safe_key, row.artifact_path, target)
    notes = [f"Moved {row.artifact_path} to {target}"]
    if moved.created_release:
        notes.append(f"created {target} {version_key} in the catalogue")
    if moved.dropped_source:
        notes.append(f"dropped the now empty {project_key} {version_key}")
    async with db.session() as data:
        target_project = await data.project(key=str(target)).demand(exceptions.NotFound("Project not found"))
    # The row now lives under the target, so that is the page to land on
    return await session.redirect(
        catalog_release_artifacts_get,
        success="; ".join(notes),
        committee_key=str(target_project.committee_key or committee_key),
        project_key=str(target),
        version_key=str(version_key),
    )


@admin.typed
async def catalog_release_artifact_relocate_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _artifact: Literal["artifact"],
    _relocate: Literal["relocate"],
    query_args: CatalogArtifactArgs,
) -> str:
    """
    URL: GET /catalog/<committee_key>/project/<project_key>/release/<version_key>/artifact/relocate

    Confirm pointing one artifact row at the directory its files really live in.
    """
    return await _catalog_artifact_relocate_page(committee_key, project_key, version_key, query_args.path)


@admin.typed
async def catalog_release_artifact_relocate_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _artifact: Literal["artifact"],
    _relocate: Literal["relocate"],
    relocate_form: CatalogArtifactRelocateForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/project/<project_key>/release/<version_key>/artifact/relocate

    Apply the relocation, once something answers at the new location or the override is ticked.
    """
    directory = relocate_form.directory.strip().strip("/")
    try:
        new_directory = safe.RelPath(directory) if directory else None
    except ValueError as error:
        raise exceptions.BadRequest(f"Invalid directory: {error}") from error
    release, row = await _catalog_artifact_row(project_key, version_key, relocate_form.artifact_path)
    urls = _catalog_artifact_urls(row, str(new_directory) if new_directory else None, release.is_archived)
    statuses = await _catalog_head_statuses(urls.values())
    missing = [role for role, url in urls.items() if not _catalog_location_ok(statuses.get(url))]
    if missing and not relocate_form.force:
        return await session.redirect(
            catalog_release_artifact_relocate_get,
            error=f"Nothing answers at the new location for the {', '.join(missing)}."
            " Tick 'Save anyway' to relocate regardless.",
            committee_key=str(committee_key),
            project_key=str(project_key),
            version_key=str(version_key),
            path=row.artifact_path,
        )
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.relocate_artifact(release.safe_key, row.artifact_path, new_directory)
    return await session.redirect(
        catalog_release_artifacts_get,
        success=f"Relocated {row.artifact_path} to {directory or 'the dist root'}",
        committee_key=str(committee_key),
        project_key=str(project_key),
        version_key=str(version_key),
    )


@admin.typed
async def catalog_release_artifact_remove_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _artifact: Literal["artifact"],
    _remove: Literal["remove"],
    remove_form: CatalogArtifactRemoveForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/project/<project_key>/release/<version_key>/artifact/remove

    Delete one unmanaged artifact row, such as a duplicate the seed filed under the wrong project.
    """
    release, row = await _catalog_artifact_row(project_key, version_key, remove_form.artifact_path)
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.remove_artifact(release.safe_key, row.artifact_path)
    return await session.redirect(
        catalog_release_artifacts_get,
        success=f"Removed {row.artifact_path}",
        committee_key=str(committee_key),
        project_key=str(project_key),
        version_key=str(version_key),
    )


@admin.typed
async def catalog_release_artifacts_check_post(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _artifacts: Literal["artifacts"],
    _check: Literal["check"],
    _check_form: form.Empty,
) -> str:
    """
    URL: POST /catalog/<committee_key>/project/<project_key>/release/<version_key>/artifacts/check

    Send a HEAD request to every recorded location for the release's files and show what answered.
    """
    return await _catalog_release_artifacts_page(committee_key, project_key, version_key, check=True)


@admin.typed
async def catalog_release_artifacts_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _artifacts: Literal["artifacts"],
) -> str:
    """
    URL: GET /catalog/<committee_key>/project/<project_key>/release/<version_key>/artifacts

    List a release's artifact rows with where each is published, and offer to relocate or remove them.
    """
    return await _catalog_release_artifacts_page(committee_key, project_key, version_key, check=False)


@admin.typed
async def catalog_release_artifacts_move_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _artifacts: Literal["artifacts"],
    _move: Literal["move"],
) -> str:
    """
    URL: GET /catalog/<committee_key>/project/<project_key>/release/<version_key>/artifacts/move

    Confirm moving an unannounced release's files to another directory on dist.
    """
    return await _catalog_dist_move_page(committee_key, project_key, version_key)


@admin.typed
async def catalog_release_artifacts_move_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _artifacts: Literal["artifacts"],
    _move: Literal["move"],
    move_form: CatalogDistMoveForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/project/<project_key>/release/<version_key>/artifacts/move

    Move the files in dist in one commit, then point the release's rows at the new directory.
    """
    directory = move_form.directory.strip().strip("/")
    try:
        new_directory = safe.RelPath(directory)
    except ValueError as error:
        raise exceptions.BadRequest(f"Invalid directory: {error}") from error
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound("Release not found")
        )
    page = {"committee_key": str(committee_key), "project_key": str(project_key), "version_key": str(version_key)}
    try:
        async with storage.write(session) as write:
            wafa = write.as_foundation_admin()
            moved = await wafa.catalogue.move_release_on_dist(
                release.safe_key, new_directory, whole_directory=(move_form.scope == "Whole directory")
            )
    except storage.AccessError as error:
        return await session.redirect(catalog_release_artifacts_move_get, error=str(error), **page)
    except svn.CommandExecutionError as error:
        return await session.redirect(
            catalog_release_artifacts_move_get, error=f"SVN refused the move: {svn.error_message(error)}", **page
        )
    landed = f" in r{moved.svn_revision}" if (moved.svn_revision is not None) else ""
    return await session.redirect(
        catalog_release_artifacts_get, success=f"Moved {moved.files} file(s) to {directory}{landed}", **page
    )


async def _catalog_artifact_move_page(
    committee_key: safe.CommitteeKey, project_key: safe.ProjectKey, version_key: safe.VersionKey, artifact_path: str
) -> str:
    release, row = await _catalog_artifact_row(project_key, version_key, artifact_path)
    async with db.session() as data:
        projects = await data.project().order_by(sql.Project.key).all()
    targets = [p for p in projects if str(p.key) != str(project_key)]
    rendered_form = await form.render(
        model_cls=CatalogArtifactMoveForm,
        action=f"{_catalog_release_url(str(committee_key), str(project_key), str(version_key))}/artifact/move",
        submit_label="Move artifact",
        defaults={"artifact_path": row.artifact_path},
        custom={
            "target_project": _catalog_select(
                "target_project",
                [(str(p.key), p.name or str(p.key)) for p in targets],
                "Choose a project",
            )
        },
    )
    intro = htpy.div[
        htpy.p[
            htpy.code[row.artifact_path],
            f" moves out of {project_key} {release.version} and into the same version under another project.",
        ],
        htpy.p(".text-muted")[
            "Only the catalogue attribution moves; the file stays where it is in dist. The release is"
            " created under the target if that version isn't catalogued there yet, and this one goes"
            " if the move leaves it empty."
        ],
    ]
    return await template.render(
        "catalog-confirm.html",
        heading=f"Move {row.artifact_path}",
        committee_key=str(committee_key),
        intro=intro,
        form=rendered_form,
    )


async def _catalog_artifact_relocate_page(
    committee_key: safe.CommitteeKey, project_key: safe.ProjectKey, version_key: safe.VersionKey, artifact_path: str
) -> str:
    release, row = await _catalog_artifact_row(project_key, version_key, artifact_path)
    urls = _catalog_artifact_urls(row, row.download_path_suffix, release.is_archived)
    statuses = await _catalog_head_statuses(urls.values())
    intro = htpy.div[
        htpy.p[
            htpy.code[row.artifact_path],
            " is recorded in ",
            htpy.code[row.download_path_suffix] if row.download_path_suffix else "the dist root",
            ", which publishes it at:",
        ],
        _catalog_location_list(urls, statuses),
        htpy.p(".text-muted.mt-3")["The new location is checked the same way before saving."],
    ]
    rendered_form = await form.render(
        model_cls=CatalogArtifactRelocateForm,
        action=f"{_catalog_release_url(str(committee_key), str(project_key), str(version_key))}/artifact/relocate",
        submit_label="Relocate",
        defaults={"artifact_path": row.artifact_path, "directory": row.download_path_suffix or ""},
    )
    return await template.render(
        "catalog-confirm.html",
        heading=f"Relocate {row.artifact_path}",
        committee_key=str(committee_key),
        intro=intro,
        form=rendered_form,
    )


async def _catalog_artifact_row(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, artifact_path: str
) -> tuple[sql.Release, sql.Artifact]:
    if not artifact_path:
        raise exceptions.BadRequest("Choose an artifact.")
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound("Release not found")
        )
        row = await data.artifact(release_key=release.key, artifact_path=artifact_path, _unannounced=True).demand(
            exceptions.NotFound("Artifact not found")
        )
    return release, row


async def _catalog_artifact_row_element(
    base: str, row: sql.Artifact, urls: dict[str, str], statuses: dict[str, int | None] | None
) -> htpy.Element:
    # A managed row keeps ATR's provenance and its workflow lives here, so Move and Remove are greyed
    remove_form = await form.render(
        model_cls=CatalogArtifactRemoveForm,
        action=f"{base}/artifact/remove",
        form_classes=".d-inline",
        submit_classes="btn-sm btn-outline-danger",
        submit_label="Remove",
        confirm=f"Remove the catalogue row for {row.artifact_path}?",
        defaults={"artifact_path": row.artifact_path},
        submit_disabled=row.managed,
    )
    encoded = urllib.parse.quote(row.artifact_path, safe="")
    relocate = htpy.a(".btn.btn-sm.btn-outline-secondary.me-1", href=f"{base}/artifact/relocate?path={encoded}")[
        "Relocate"
    ]
    move: htpy.Element = htpy.a(".btn.btn-sm.btn-outline-secondary.me-1", href=f"{base}/artifact/move?path={encoded}")[
        "Move"
    ]
    if row.managed:
        move = htpy.span(".btn.btn-sm.btn-outline-secondary.me-1.disabled", title="managed by ATR")["Move"]
    return htpy.tr[
        htpy.td[htpy.code[row.artifact_path]],
        htpy.td[htpy.code[row.download_path_suffix] if row.download_path_suffix else htpy.em["dist root"]],
        htpy.td["Yes" if row.managed else "No"],
        htpy.td[f"r{row.svn_revision}" if row.svn_revision else ""],
        htpy.td[_catalog_location_list(urls, statuses)],
        htpy.td[relocate, move, remove_form],
    ]


def _catalog_artifact_urls(row: sql.Artifact, directory: str | None, archived: bool) -> dict[str, str]:
    return catalog.published_urls(
        directory, row.artifact_path, row.signature_path, row.checksum_path, row.sbom_path, archived
    )


async def _catalog_dist_move_page(
    committee_key: safe.CommitteeKey, project_key: safe.ProjectKey, version_key: safe.VersionKey
) -> str:
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound("Release not found")
        )
        rows = (
            await data.artifact(release_key=release.key, _unannounced=True).order_by(sql.Artifact.artifact_path).all()
        )
    directories = sorted({row.download_path_suffix or "the dist root" for row in rows})
    intro = htpy.div[
        htpy.p[
            f"{project_key} {release.version} has {len(rows)} recorded file(s) in ",
            ", ".join(directories),
            ". ATR moves them on dist in one commit as you, then points the rows at the new directory.",
        ],
        htpy.ul[[htpy.li[htpy.code[row.artifact_path]] for row in rows]],
        htpy.p(".text-muted")[
            "Only a release that's published but not yet announced can move, as the announcement"
            " links to wherever the files are when it goes out."
        ],
    ]
    rendered_form = await form.render(
        model_cls=CatalogDistMoveForm,
        action=f"{_catalog_release_url(str(committee_key), str(project_key), str(version_key))}/artifacts/move",
        submit_label="Move on dist",
        defaults={"directory": directories[0] if (len(directories) == 1) else ""},
    )
    return await template.render(
        "catalog-confirm.html",
        heading=f"Move {project_key} {release.version} on dist",
        committee_key=str(committee_key),
        intro=intro,
        form=rendered_form,
    )


async def _catalog_head_statuses(urls: Iterable[str]) -> dict[str, int | None]:
    # One HEAD per distinct URL, following closer.lua's redirect so the answer is about the
    # file on a mirror rather than the redirector. A host that refuses HEAD or doesn't answer
    # in time reads as unknown, not missing
    unique = list(dict.fromkeys(urls))
    semaphore = asyncio.Semaphore(6)

    async def _head(session: aiohttp.ClientSession, url: str) -> int | None:
        async with semaphore:
            try:
                async with session.head(url, allow_redirects=True) as response:
                    return response.status
            except aiohttp.ClientError, TimeoutError:
                return None

    timeout = aiohttp.ClientTimeout(total=_CATALOG_HEAD_TIMEOUT)
    async with util.create_secure_session(timeout=timeout) as session:
        statuses = await asyncio.gather(*(_head(session, url) for url in unique))
    return dict(zip(unique, statuses, strict=True))


def _catalog_location_badge(status: int | None) -> htpy.Element:
    if status is None:
        return htpy.span(".badge.text-bg-secondary")["no answer"]
    if _catalog_location_ok(status):
        return htpy.span(".badge.text-bg-success")["ok"]
    if status == 404:
        return htpy.span(".badge.text-bg-danger")["missing"]
    return htpy.span(".badge.text-bg-warning")[f"HTTP {status}"]


def _catalog_location_list(urls: dict[str, str], statuses: dict[str, int | None] | None) -> htpy.Element:
    return htpy.ul(".list-unstyled.mb-0")[
        [
            htpy.li[
                f"{role}: ",
                htpy.a(href=url)[url],
                (" ", _catalog_location_badge(statuses.get(url))) if (statuses is not None) else "",
            ]
            for role, url in urls.items()
        ]
    ]


def _catalog_location_ok(status: int | None) -> bool:
    return (status is not None) and (200 <= status < 300)


async def _catalog_release_artifacts_page(
    committee_key: safe.CommitteeKey, project_key: safe.ProjectKey, version_key: safe.VersionKey, check: bool
) -> str:
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound("Release not found")
        )
        rows = (
            await data.artifact(release_key=release.key, _unannounced=True).order_by(sql.Artifact.artifact_path).all()
        )
    base = _catalog_release_url(str(committee_key), str(project_key), str(version_key))
    urls_by_row = {
        row.artifact_path: _catalog_artifact_urls(row, row.download_path_suffix, release.is_archived) for row in rows
    }
    statuses = None
    if check:
        statuses = await _catalog_head_statuses(url for urls in urls_by_row.values() for url in urls.values())
    body = [await _catalog_artifact_row_element(base, row, urls_by_row[row.artifact_path], statuses) for row in rows]
    table = htpy.table(".table")[
        htpy.thead[
            htpy.tr[
                htpy.th["File"],
                htpy.th["Directory"],
                htpy.th["Managed"],
                htpy.th["SVN"],
                htpy.th["Published at"],
                htpy.th["Actions"],
            ]
        ],
        htpy.tbody[body],
    ]
    check_form = await form.render(
        model_cls=form.Empty,
        action=f"{base}/artifacts/check",
        form_classes=".d-inline",
        submit_classes="btn-outline-primary",
        submit_label="Check locations",
        empty=True,
    )
    # The announcement links to wherever the files are, so only an unannounced release can move
    dist_move: htpy.Element = htpy.a(".btn.btn-outline-primary.ms-1", href=f"{base}/artifacts/move")["Move on dist"]
    if release.phase is not sql.ReleasePhase.RELEASE_PREVIEW:
        dist_move = htpy.span(".btn.btn-outline-primary.ms-1.disabled", title="only before the announcement")[
            "Move on dist"
        ]
    return await template.render(
        "catalog-artifacts.html",
        committee_key=str(committee_key),
        project_key=str(project_key),
        version=release.version,
        status="archived" if release.is_archived else "current",
        check_form=check_form,
        dist_move=dist_move,
        artifacts=table,
    )


def _catalog_release_artifacts_action(committee_key: str, project_key: str, version: str) -> htpy.Element:
    return htpy.a(
        ".btn.btn-sm.btn-outline-secondary.me-1",
        href=f"{_catalog_release_url(committee_key, project_key, version)}/artifacts",
    )["Artifacts"]


def _catalog_release_url(committee_key: str, project_key: str, version_key: str) -> str:
    return f"/admin/catalog/{committee_key}/project/{project_key}/release/{version_key}"


class CatalogReleaseMoveForm(form.Form):
    target_project: str = form.label(
        "Destination project", "The project to move this release into.", widget=form.Widget.CUSTOM, default=""
    )


@admin.typed
async def catalog_release_move_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _move: Literal["move"],
) -> str:
    """
    URL: GET /catalog/<committee_key>/project/<project_key>/release/<version_key>/move

    Confirm moving a single catalogued release to another project, across PMCs if need be.
    """
    async with db.session() as data:
        projects = await data.project().order_by(sql.Project.key).all()
    targets = [p for p in projects if str(p.key) != str(project_key)]
    rendered_form = await form.render(
        model_cls=CatalogReleaseMoveForm,
        submit_label="Move release",
        submit_classes="btn-primary",
        custom={
            "target_project": _catalog_select(
                "target_project",
                [(str(p.key), p.name or str(p.key)) for p in targets],
                "Choose a project",
            )
        },
    )
    intro = htpy.div[
        htpy.p[f"Move {version_key} out of {project_key} and into another project."],
        htpy.p(".text-muted")["Only the catalogue attribution moves; the files stay where they are in dist."],
    ]
    return await template.render(
        "catalog-confirm.html",
        heading=f"Move {project_key}-{version_key}",
        committee_key=str(committee_key),
        intro=intro,
        form=rendered_form,
    )


@admin.typed
async def catalog_release_move_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _move: Literal["move"],
    move_form: CatalogReleaseMoveForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/project/<project_key>/release/<version_key>/move

    Apply the release move.
    """
    raw = move_form.target_project.strip()
    if not raw:
        raise exceptions.BadRequest("Choose a destination project.")
    try:
        target = safe.ProjectKey(raw)
    except ValueError as error:
        raise exceptions.BadRequest(f"Invalid project key: {error}") from error
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound("Release not found")
        )
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.move_release(release.safe_key, target)
    return await session.redirect(catalog_project_get, committee_key=str(committee_key), project_key=str(project_key))


class CatalogReleaseArchiveForm(form.Form):
    confirm_archive: Literal["ARCHIVE RELEASE"] = form.label("Confirmation", "Type ARCHIVE RELEASE to confirm.")


@admin.typed
async def catalog_release_archive_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _archive: Literal["archive"],
) -> str:
    """
    URL: GET /catalog/<committee_key>/project/<project_key>/release/<version_key>/archive

    Confirm archiving a single catalogued release and removing its files from the distribution area.
    """
    rendered_form = await form.render(
        model_cls=CatalogReleaseArchiveForm,
        submit_label="Archive release",
        submit_classes="btn-danger",
    )
    intro = htpy.p[f"Archive {version_key}. It will be archived and its files removed from the distribution area."]
    return await template.render(
        "catalog-confirm.html",
        heading=f"Archive {project_key}-{version_key}",
        committee_key=str(committee_key),
        intro=intro,
        form=rendered_form,
    )


@admin.typed
async def catalog_release_archive_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _archive: Literal["archive"],
    _archive_form: CatalogReleaseArchiveForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/project/<project_key>/release/<version_key>/archive

    Mark a single catalogued release as archived and remove its files from the distribution area.
    """
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound("Release not found")
        )
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.archive_release(release.safe_key)
    return await session.redirect(catalog_project_get, committee_key=str(committee_key), project_key=str(project_key))


@admin.typed
async def catalog_release_restore_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _restore: Literal["restore"],
    _restore_form: form.Empty,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/project/<project_key>/release/<version_key>/restore

    Bring a single archived release back to current.
    """
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound("Release not found")
        )
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.restore_release(release.safe_key)
    return await session.redirect(catalog_project_get, committee_key=str(committee_key), project_key=str(project_key))


class CatalogReleaseDateForm(form.Form):
    released: datetime.date = form.label(
        "Release date",
        "The day the release was made, taken as UTC. A catalogued historical release is dated"
        " from when its files reached the archive, which can run days behind the vote.",
        required=True,
    )


@admin.typed
async def catalog_release_date_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _date: Literal["date"],
) -> str:
    """
    URL: GET /catalog/<committee_key>/project/<project_key>/release/<version_key>/date

    Offer to correct the release date of a single catalogued release.
    """
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound("Release not found")
        )
    current = release.released.date().isoformat() if (release.released is not None) else None
    rendered_form = await form.render(
        model_cls=CatalogReleaseDateForm,
        submit_label="Set release date",
        submit_classes="btn-primary",
        defaults={"released": release.released.date()} if (release.released is not None) else None,
    )
    intro = htpy.div[
        htpy.p[f"Correct the release date of {project_key}-{version_key}."],
        htpy.p(".text-muted")[
            f"It is currently dated {current}." if current else "It has no release date recorded.",
            " The previous date stays in the lifecycle trail as a withdrawn event.",
        ],
    ]
    return await template.render(
        "catalog-confirm.html",
        heading=f"Date {project_key}-{version_key}",
        committee_key=str(committee_key),
        intro=intro,
        form=rendered_form,
    )


@admin.typed
async def catalog_release_date_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _project: Literal["project"],
    project_key: safe.ProjectKey,
    _release: Literal["release"],
    version_key: safe.VersionKey,
    _date: Literal["date"],
    date_form: CatalogReleaseDateForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/project/<project_key>/release/<version_key>/date

    Apply the corrected release date.
    """
    released = datetime.datetime.combine(date_form.released, datetime.time.min, tzinfo=datetime.UTC)
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound("Release not found")
        )
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.catalogue.redate_release(release.safe_key, released)
    return await session.redirect(catalog_project_get, committee_key=str(committee_key), project_key=str(project_key))


_CATALOG_PREVIEW_LIMIT: Final[int] = 50


class CatalogImportForm(form.Form):
    projects: form.File = form.label("Projects CSV", "Optional.")
    releases: form.File = form.label("Releases CSV", "Optional.")
    artifacts: form.File = form.label("Artifacts CSV", "Optional.")
    overwrite: form.Bool = form.label(
        "Overwrite everything for this PMC",
        "Delete anything the files do not list, so the files become the whole catalogue for this PMC."
        " Left unticked, rows are matched against what is already there and nothing is deleted",
        default=False,
    )


class CatalogImportApplyForm(form.Form):
    token: str = form.label("Token", widget=form.Widget.HIDDEN)
    confirm_overwrite: str = form.label(
        "Confirmation", f"Type {_CATALOG_OVERWRITE_CONFIRMATION} to confirm.", default=""
    )


@dataclasses.dataclass
class CatalogExportArgs:
    table: str = ""


@admin.typed
async def catalog_export_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _export: Literal["export"],
    query_args: CatalogExportArgs,
) -> web.QuartResponse:
    """
    URL: GET /catalog/<committee_key>/export

    Download the committee's current entries for one table as a CSV.
    """
    table = query_args.table
    async with db.session() as data:
        try:
            content = await catalogue_import.export_table(data, str(committee_key), table)
        except KeyError as error:
            raise exceptions.NotFound(f"Unknown table '{table}'.") from error
    headers = {"Content-Disposition": f'attachment; filename="{committee_key}-{table}.csv"'}
    return quart.Response(content, mimetype="text/csv", headers=headers)


@admin.typed
async def catalog_import_get(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _import: Literal["import"],
) -> str:
    """
    URL: GET /catalog/<committee_key>/import

    Upload catalogue CSVs to preview against the committee.
    """
    rendered_form = await form.render(
        model_cls=CatalogImportForm,
        submit_label="Preview import",
        submit_classes="btn-primary",
    )
    return await template.render("catalog-import.html", committee_key=str(committee_key), form=rendered_form)


@admin.typed
async def catalog_import_post(
    _session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _import: Literal["import"],
    import_form: CatalogImportForm,
) -> str:
    """
    URL: POST /catalog/<committee_key>/import

    Store the uploads and show the classified diff, grouped by table.
    """
    files = _catalog_import_files(import_form)
    if not files:
        raise exceptions.BadRequest("Upload at least one CSV.")
    mode = catalogue_diff.Mode.REPLACE if import_form.overwrite else catalogue_diff.Mode.ADDITIVE
    token = await catalogue_import.store_uploads(files, str(committee_key), mode)
    rows = await asyncio.to_thread(catalogue_import.read_uploads, token)
    async with db.session() as data:
        diff = await _catalog_import_diff(data, str(committee_key), rows, mode)
    # The apply recomputes the diff, and refuses if the catalogue has moved since this preview
    await asyncio.to_thread(catalogue_import.record_fingerprint, token, catalogue_diff.fingerprint(diff))
    apply_form = await form.render(
        model_cls=CatalogImportApplyForm,
        action=util.as_url(catalog_import_apply_post, committee_key=str(committee_key)),
        submit_label="Apply import",
        submit_classes="btn-danger",
        defaults={"token": token},
        skip=None if (mode is catalogue_diff.Mode.REPLACE) else ["confirm_overwrite"],
    )
    return await template.render(
        "catalog-import-preview.html",
        committee_key=str(committee_key),
        preview=_catalog_import_preview(diff),
        form=apply_form,
    )


@admin.typed
async def catalog_import_apply_post(
    session: web.Committer,
    _catalog: Literal["catalog"],
    committee_key: safe.CommitteeKey,
    _import: Literal["import"],
    _apply: Literal["apply"],
    apply_form: CatalogImportApplyForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /catalog/<committee_key>/import/apply

    Re-read the stored uploads, recompute the diff under the write lock, and apply it.
    """
    token = apply_form.token.strip()
    try:
        rows = await asyncio.to_thread(catalogue_import.read_uploads, token)
    except KeyError as error:
        raise exceptions.BadRequest("The upload has expired; please upload again.") from error
    if await asyncio.to_thread(catalogue_import.committee_of, token) != str(committee_key):
        raise exceptions.BadRequest("That upload was previewed against a different committee.")
    mode = await asyncio.to_thread(catalogue_import.mode_of, token)
    if (mode is catalogue_diff.Mode.REPLACE) and (apply_form.confirm_overwrite != _CATALOG_OVERWRITE_CONFIRMATION):
        raise exceptions.BadRequest(f"Type {_CATALOG_OVERWRITE_CONFIRMATION} to confirm the overwrite.")
    previewed = await asyncio.to_thread(catalogue_import.fingerprint_of, token)
    try:
        async with storage.write(session) as write:
            catalogue_writer = write.as_foundation_admin().catalogue
            diff = await catalogue_writer.import_catalogue_csvs(rows, str(committee_key), mode, previewed)
    except catalogue_import.StaleError as error:
        raise exceptions.Conflict(
            "The catalogue changed since this import was previewed, so nothing was written."
            " Upload the files again to see what would happen now."
        ) from error
    finally:
        await asyncio.to_thread(catalogue_import.discard, token)
    counts = diff.counts
    if diff.refused:
        raise exceptions.BadRequest(f"Nothing was imported: {counts['conflict']} conflicts. Upload again to see them.")
    return await session.redirect(
        catalog_committee_get,
        committee_key=str(committee_key),
        success=f"Imported: {_catalog_import_summary(diff)}",
    )


def _catalog_import_files(import_form: CatalogImportForm) -> dict[str, datastructures.FileStorage]:
    # Each table has its own optional picker, so which CSV is which comes from the field, not
    # the uploaded file's name
    files: dict[str, datastructures.FileStorage] = {}
    for name in ("projects", "releases", "artifacts"):
        upload = getattr(import_form, name)
        if (upload is not None) and upload.filename:
            files[name] = upload
    return files


async def _catalog_import_diff(
    data: db.Session, committee_key: str, rows: dict[str, list[dict[str, str]]], mode: catalogue_diff.Mode
) -> catalogue_diff.CatalogueDiff:
    snapshot = await catalogue_import.build_snapshot(data, committee_key)
    return catalogue_diff.classify(rows, snapshot, committee_key, mode)


def _catalog_capped(items: list[str]) -> list[htm.Element]:
    shown = [htpy.li[item] for item in items[:_CATALOG_PREVIEW_LIMIT]]
    if len(items) > _CATALOG_PREVIEW_LIMIT:
        shown.append(htpy.li[f"... and {len(items) - _CATALOG_PREVIEW_LIMIT} more"])
    return shown


def _catalog_import_summary(diff: catalogue_diff.CatalogueDiff) -> str:
    counts = diff.counts
    parts = [f"{counts['add']} adds", f"{counts['delete']} deletes"]
    if counts["release_repoint"]:
        parts.append(f"{counts['release_repoint']} release repoints")
    if counts["artifact_repoint"]:
        parts.append(f"{counts['artifact_repoint']} artifact repoints")
    if counts["unchanged"]:
        parts.append(f"{counts['unchanged']} unchanged")
    parts.append(f"{counts['conflict']} conflicts")
    return ", ".join(parts) + "."


def _catalog_import_preview(diff: catalogue_diff.CatalogueDiff) -> htm.Element:
    sections: list[htm.Element] = [htpy.p[_catalog_import_summary(diff)]]
    for warning in diff.warnings:
        sections.append(htm.div(".alert.alert-warning")[warning])
    if diff.project_deletions or diff.release_deletions or diff.artifact_deletions:
        sections.append(htpy.h2["Deletions"])
        sections.append(
            htm.div(".alert.alert-danger")[
                "Your files replace this committee's catalogue, so these are removed. Check you have"
                " all the data to import, or that you are happy for anything unspecified to be deleted."
            ]
        )
        deletions = [f"project {key}, and its releases and artifacts" for key in diff.project_deletions]
        deletions += [f"release {key}, and its artifacts" for key in diff.release_deletions]
        deletions += [f"artifact {pk[2]} from {pk[0]} {pk[1]}" for pk in diff.artifact_deletions]
        sections.append(htpy.ul[_catalog_capped(deletions)])
    if diff.conflicts:
        sections.append(htpy.h2["Conflicts"])
        sections.append(htpy.ul[_catalog_capped([f"{c.table} {c.key}: {c.reason}" for c in diff.conflicts])])
    project_adds = [add for add in diff.adds if isinstance(add, catalogue_rows.ProjectRow)]
    release_adds = [add for add in diff.adds if isinstance(add, catalogue_rows.ReleaseRow)]
    artifact_adds = [add for add in diff.adds if isinstance(add, catalogue_rows.ArtifactRow)]
    if project_adds or release_adds:
        sections.append(htpy.h2["Projects and releases to add"])
        sections.append(htpy.ul[_catalog_capped([str(add.key) for add in project_adds + release_adds])])
    if diff.release_repoints:
        sections.append(htpy.h2["Releases to repoint"])
        sections.append(
            htpy.ul[_catalog_capped([f"{repoint.key} to {repoint.to_project}" for repoint in diff.release_repoints])]
        )
    if artifact_adds or diff.artifact_repoints:
        sections.append(htpy.h2["Artifacts"])
        rows = [htpy.li[f"add {add.artifact_path} to {add.project_key} {add.version}"] for add in artifact_adds]
        rows += [
            htpy.li[f"repoint {repoint.dist[1]} to {repoint.to_row.project_key} {repoint.to_row.version}"]
            for repoint in diff.artifact_repoints
        ]
        sections.append(htpy.ul[rows])
    return htpy.div[sections]


@admin.typed
async def current_release_delete_get(
    _session: web.Committer,
    _current_releases: Literal["current/releases"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    _delete: Literal["delete"],
) -> str:
    """
    URL: GET /current/releases/<project_key>/<version_key>/delete

    Confirm permanent deletion of a single release and its files.
    """
    release_key = sql.release_key(str(project_key), str(version_key))
    async with db.session() as data:
        release = await data.release(key=release_key, _project=True).demand(exceptions.NotFound("Release not found"))
    rendered_form = await form.render(
        model_cls=DeleteReleaseConfirmForm,
        submit_label="Delete this release permanently",
        submit_classes="btn-danger",
    )
    return await template.render(
        "current-release-delete.html",
        release=release,
        form=rendered_form,
    )


@admin.typed
async def current_release_delete_post(
    session: web.Committer,
    _current_releases: Literal["current/releases"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    _delete: Literal["delete"],
    _delete_form: DeleteReleaseConfirmForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /current/releases/<project_key>/<version_key>/delete

    Permanently delete a single release and its associated data and files.
    """
    release_key = sql.release_key(str(project_key), str(version_key))
    await _delete_releases(session, [release_key])
    return await session.redirect(catalog_get, tab="releases")


@admin.typed
async def data(_session: web.Committer, _data: Literal["data"], query_args: DataQuery) -> str:
    """
    URL: GET /data
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    if query_args.search and (len(query_args.search) > _DATA_SEARCH_MAX_LENGTH):
        raise exceptions.BadRequest(f"Search terms are limited to {_DATA_SEARCH_MAX_LENGTH} characters")
    args = quart.request.args
    return await _database_page(args.get("tab", "data"), args.get("model", "Committee"), query_args)


@admin.typed
async def data_post(session: web.Committer, _data: Literal["data"], _form: UpdateKeysForm) -> web.WerkzeugResponse:
    if _keys_update_gated():
        await quart.flash("Updating keys is unavailable while ATR publishes to the release area.", "error")
        return await session.redirect(data, tab="update-keys")
    try:
        pid = await _update_keys(session.asf_uid)
        log.info(f"Keys update process started with PID {pid}")
        await quart.flash(f"Successfully started key update process with PID {pid}", "success")
    except Exception as e:
        detail = _format_exception_location(e)
        log.exception(f"Failed to start key update process: {detail}")
        await quart.flash(f"Failed to update keys: {detail}", "error")
    return await session.redirect(data, tab="update-keys")


@admin.typed
async def delete_test_openpgp_keys_get(
    _session: web.Committer, _delete_test_openpgp_keys: Literal["delete-test-openpgp-keys"]
) -> web.Response:
    """
    URL: GET /delete-test-openpgp-keys

    Display the form to delete test user OpenPGP keys.
    This is a test-only endpoint so doesn't need any of the usual UI.
    """
    if not config.is_test_mode():
        return quart.abort(404)

    rendered_form = await form.render(
        model_cls=form.Empty,
        submit_label="Delete all OpenPGP keys for test user",
        empty=True,
    )
    return web.ElementResponse(rendered_form)


@admin.typed
async def delete_test_openpgp_keys_post(
    session: web.Committer, _delete_test_openpgp_keys: Literal["delete-test-openpgp-keys"], _form: form.Empty
) -> web.Response:
    """
    URL: POST /delete-test-openpgp-keys

    Delete all test user OpenPGP keys and their links.
    """
    if not config.is_test_mode():
        return quart.abort(404)

    test_uid = "test"
    try:
        async with storage.write() as write:
            wafc = write.as_foundation_committer()
            delete_outcome = await wafc.keys.test_user_delete_all(test_uid)
            deleted_count = delete_outcome.result_or_raise()

        await quart.flash(
            f"Successfully deleted {util.plural(deleted_count, 'OpenPGP key')} "
            "and their associated links for test user.",
            "success",
        )
    except Exception as e:
        log.exception("Error deleting test user keys:")
        await quart.flash(f"Error deleting test user keys: {e!s}", "error")

    return await session.redirect(get.keys.keys)


@admin.typed
async def dist_rule_delete_post(
    session: web.Committer,
    _dist_rules: Literal["dist-rules"],
    _delete: Literal["delete"],
    action_form: DistRuleActionForm,
) -> str | web.WerkzeugResponse:
    if not action_form.confirmed:
        changes = await _dist_rule_changes_setting(action_form.rule_id, False)
        if changes:
            return await _dist_rule_action_confirm_page(
                "Delete a dist watcher rule", changes, util.as_url(dist_rule_delete_post), action_form.rule_id
            )
    async with storage.write(session) as write:
        await write.as_foundation_admin().dist_rule.delete(action_form.rule_id)
    await quart.flash("Deleted the rule.", "success")
    return await session.redirect(catalog_get, tab="dist-rules")


@admin.typed
async def dist_rule_disable_post(
    session: web.Committer,
    _dist_rules: Literal["dist-rules"],
    _disable: Literal["disable"],
    action_form: DistRuleActionForm,
) -> str | web.WerkzeugResponse:
    if not action_form.confirmed:
        changes = await _dist_rule_changes_setting(action_form.rule_id, False)
        if changes:
            return await _dist_rule_action_confirm_page(
                "Disable a dist watcher rule", changes, util.as_url(dist_rule_disable_post), action_form.rule_id
            )
    async with storage.write(session) as write:
        await write.as_foundation_admin().dist_rule.set_enabled(action_form.rule_id, False)
    await quart.flash("Disabled the rule.", "success")
    return await session.redirect(catalog_get, tab="dist-rules")


@admin.typed
async def dist_rule_enable_post(
    session: web.Committer,
    _dist_rules: Literal["dist-rules"],
    _enable: Literal["enable"],
    action_form: DistRuleActionForm,
) -> str | web.WerkzeugResponse:
    if not action_form.confirmed:
        changes = await _dist_rule_changes_setting(action_form.rule_id, True)
        if changes:
            return await _dist_rule_action_confirm_page(
                "Enable a dist watcher rule", changes, util.as_url(dist_rule_enable_post), action_form.rule_id
            )
    async with storage.write(session) as write:
        try:
            await write.as_foundation_admin().dist_rule.set_enabled(action_form.rule_id, True)
        except storage.AccessError as exc:
            await quart.flash(str(exc), "error")
            return await session.redirect(catalog_get, tab="dist-rules")
    await quart.flash("Enabled the rule.", "success")
    return await session.redirect(catalog_get, tab="dist-rules")


@admin.typed
async def dist_rules_add_confirm_post(
    session: web.Committer,
    _dist_rules: Literal["dist-rules"],
    _add: Literal["add"],
    _confirm: Literal["confirm"],
    confirm_form: AddDistRuleConfirmForm,
) -> web.WerkzeugResponse:
    return await _dist_rule_add(session, confirm_form)


@admin.typed
async def dist_rules_add_post(
    session: web.Committer, _dist_rules: Literal["dist-rules"], add_form: AddDistRuleForm
) -> str | web.WerkzeugResponse:
    error = _dist_rule_validation_error(add_form)
    if error is not None:
        await quart.flash(error, "error")
        return await session.redirect(catalog_get, tab="dist-rules")
    proposed = dist_rules.Row(
        str(add_form.kind),
        _blank_to_none(add_form.committee),
        _blank_to_none(add_form.subproject),
        _blank_to_none(add_form.pattern),
        _blank_to_none(add_form.target),
    )
    changes = await _dist_rule_changes_adding(proposed)
    if not changes:
        return await _dist_rule_add(session, add_form)
    title = "Add a dist watcher rule"
    confirm = await form.render(
        model_cls=AddDistRuleConfirmForm,
        action=util.as_url(dist_rules_add_confirm_post),
        submit_label="Continue",
        cancel_url=util.as_url(catalog_get, tab="dist-rules"),
        defaults=add_form.model_dump(exclude={"csrf_token"}),
    )
    return await _dist_rule_confirm_page(title, changes, confirm)


@admin.typed
async def distributions_import_apply_post(
    session: web.Committer,
    _distributions: Literal["distributions"],
    _import: Literal["import"],
    _apply: Literal["apply"],
    apply_form: DistributionImportApplyForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /distributions/import/apply
    """
    try:
        packages = [purl.expected_package(item) for item in apply_form.purls]
    except ValueError as e:
        return await session.redirect(system_get, tab="distribution-import", error=f"Invalid Package URL: {e}")
    async with storage.write(session) as write:
        try:
            added = await write.as_foundation_admin().distributions.expected_add(apply_form.project_key, packages)
        except storage.AccessError as e:
            return await session.redirect(system_get, tab="distribution-import", error=f"Error adding packages: {e}")
    return await session.redirect(
        get.projects.view,
        project_key=str(apply_form.project_key),
        tab="third-party-distribution",
        success=f"{util.plural(added, 'package', include_count=True)} added.",
    )


@admin.typed
async def distributions_import_post(
    session: web.Committer,
    _distributions: Literal["distributions"],
    _import: Literal["import"],
    import_form: DistributionImportForm,
) -> str | web.WerkzeugResponse:
    """
    URL: POST /distributions/import

    Search repository.apache.org for a groupId and version, and preview the packages to add.
    """
    group_id = import_form.group_id.strip()
    try:
        safe.OwnerNamespace(group_id.removesuffix("*"))
    except ValueError as e:
        return await session.redirect(system_get, tab="distribution-import", error=f"Invalid groupId: {e}")
    async with db.session() as data:
        project = await data.project(key=str(import_form.project_key)).demand(
            exceptions.NotFound(f"Project '{import_form.project_key}' not found.")
        )
        expected = await data.expected_distribution(project_key=project.key).all()
    try:
        pairs = await shared.distribution.maven_packages_from_repository(group_id, str(import_form.version))
    except shared.distribution.DistributionError as e:
        return await session.redirect(system_get, tab="distribution-import", error=str(e))

    page = htm.Block()
    page.h1["Import expected distributions"]
    page.p[
        f"repository.apache.org has {util.plural(len(pairs), 'artifact', include_count=True)} under ",
        htm.code[group_id],
        f" at version {import_form.version}. Ticked packages are added to the expected distributions of ",
        htm.a(href=util.as_url(get.projects.view, project_key=project.key, tab="third-party-distribution"))[
            project.display_name
        ],
        ".",
    ]
    new_purls, already, unrecordable = _distribution_import_split(project.key, pairs, expected)
    if new_purls:
        page.append(
            await form.render(
                model_cls=DistributionImportApplyForm,
                action=util.as_url(distributions_import_apply_post),
                submit_label="Add packages",
                cancel_url=util.as_url(system_get, tab="distribution-import"),
                defaults={"project_key": project.key, "purls": new_purls},
            )
        )
    else:
        page.p["There is nothing new to add."]
    if already:
        page.h2["Already expected"]
        page.ul[*[htm.li[htm.code[item]] for item in already]]
    if unrecordable:
        page.h2["Cannot be added"]
        page.p["These names contain characters that ATR does not accept in a package name."]
        page.ul[*[htm.li[htm.code[item]] for item in unrecordable]]
    return await template.render("admin-blank.html", title="Import expected distributions", content=page.collect())


@admin.typed
async def logs(_session: web.Committer, _logs: Literal["logs"]) -> web.QuartResponse:
    """
    URL: GET /logs
    """
    _require_non_production_mode()
    recent_logs = log.get_recent_logs()
    if recent_logs is None:
        raise errors.ASFQuartException("Debug logging not initialised", errorcode=404)
    return web.TextResponse("\n".join(recent_logs))


@admin.typed
async def ongoing_tasks_get(
    session: web.Committer,
    _ongoing_tasks: Literal["ongoing-tasks"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision: safe.RevisionNumber,
) -> web.QuartResponse:
    """
    URL: GET /ongoing-tasks
    """
    return await _fetch_ongoing_tasks(session, project_key, version_key, revision)


@admin.typed
async def quotas_get(_session: web.Committer, _quotas: Literal["quotas"], query_args: QuotasQuery) -> str:
    """
    URL: GET /quotas?project=<project_key>

    Edit the quotas of one project.
    """
    async with db.session() as data:
        project = await data.project(key=query_args.project).demand(
            errors.ASFQuartException("Project not found", errorcode=404)
        )
    limits = quota.limits_for(project)
    defaults = quota.DEFAULT_LIMITS
    page = htm.Block()
    page.h1[f"Quotas for {project.name or project.key}"]
    page.p[
        f"The defaults are {defaults.project_bytes // _GIB:,} GiB in progress for a project,"
        f" {defaults.project_releases:,} releases in progress, {defaults.release_bytes // _GIB:,} GiB for a"
        f" release, and {defaults.release_files:,} files in a release. A limit set to its default follows the"
        " default if that changes."
    ]
    page.append(
        await form.render(
            model_cls=QuotaLimitsForm,
            action=util.as_url(quotas_post),
            submit_label="Save quotas",
            cancel_url=util.as_url(system_get, tab="quotas"),
            defaults={
                "project_key": project.key,
                "project_gib": limits.project_bytes // _GIB,
                "project_releases": limits.project_releases,
                "release_gib": limits.release_bytes // _GIB,
                "release_files": limits.release_files,
            },
        )
    )
    return await template.render("admin-blank.html", title="Quotas", content=page.collect())


@admin.typed
async def quotas_post(
    session: web.Committer, _quotas: Literal["quotas"], limits_form: QuotaLimitsForm
) -> web.WerkzeugResponse:
    """
    URL: POST /quotas
    """
    limits = quota.Limits(
        project_bytes=limits_form.project_gib * _GIB,
        project_releases=limits_form.project_releases,
        release_bytes=limits_form.release_gib * _GIB,
        release_files=limits_form.release_files,
    )
    async with storage.write(session) as write:
        await write.as_foundation_admin().project.quota_limits_set(limits_form.project_key, limits)
    await quart.flash(f"Quotas saved for {limits_form.project_key}.", "success")
    return await session.redirect(system_get, tab="quotas")


@admin.typed
async def raise_error(_session: web.Committer, _raise_error: Literal["raise-error"]) -> web.QuartResponse:
    """
    URL: GET /raise-error
    """
    raise RuntimeError("Admin test route deliberately raised an unhandled error")


@admin.typed
async def system_get(session: web.Committer, _system: Literal["system"], query_args: SystemQuery) -> str:
    return await _system_page(session, query_args)


@admin.typed
async def system_post(
    session: web.Committer, _system: Literal["system"], system_form: SystemForm
) -> web.WerkzeugResponse:
    match system_form:
        case EditBannerForm():
            return await _system_banner_set(session, system_form)
        case PresentationsVoteBypassForm():
            return await _system_presentations_vote_bypass(session, system_form)
        case RestoreBannerForm():
            return await _system_banner_restore(session, system_form)
        case SendTestMessageForm():
            return await _system_test_message(session)


@admin.typed
async def task_times(
    _session: web.Committer,
    _task_times: Literal["task-times"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision_number: safe.RevisionNumber,
) -> web.QuartResponse:
    """
    URL: GET /task-times/<project_key>/<version_key>/<revision_number>
    """
    values = []
    async with db.session() as data:
        tasks = await data.task(
            project_key=str(project_key),
            version_key=str(version_key),
            revision_number=str(revision_number),
        ).all()
        for task in tasks:
            if (task.started is None) or (task.completed is None):
                continue
            ms_elapsed = (task.completed - task.started).total_seconds() * 1000
            values.append(f"{task.task_type} {ms_elapsed:.2f}ms")

    return web.TextResponse("\n".join(values))


@admin.typed
async def tasks_list(
    _session: web.Committer,
    _tasks_list: Literal["tasks/list"],
    query_args: api.TasksListQuery,
) -> tuple[dict[str, Any], int]:
    """
    URL: GET /tasks/list

    List tasks.
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    via = sql.validate_instrumented_attribute
    async with db.session() as data:
        statement = sqlmodel.select(sql.Task).limit(query_args.limit).offset(query_args.offset)
        if query_args.status:
            if query_args.status not in sql.TaskStatus:
                raise exceptions.BadRequest(f"Invalid status: {query_args.status}")
            statement = statement.where(sql.Task.status == query_args.status)
        statement = statement.order_by(via(sql.Task.id).desc())
        paged_tasks = (await data.execute(statement)).scalars().all()
        count_statement = sqlalchemy.select(sqlalchemy.func.count(via(sql.Task.id)))
        if query_args.status:
            count_statement = count_statement.where(via(sql.Task.status) == query_args.status)
        count = (await data.execute(count_statement)).scalar_one()
    return api.TasksListResults(
        endpoint="/admin/tasks/list",
        data=paged_tasks,
        count=count,
    ).model_dump(mode="json"), 200


@admin.typed
async def test_roster_get(_session: web.Committer, _test_roster: Literal["test-roster"]) -> str:
    """
    URL: GET /test-roster

    Display the test committee roster, with forms to modify it.
    This is a test-only endpoint so doesn't need any of the usual UI.
    """
    if not config.is_test_mode():
        return quart.abort(404)

    async with db.session() as data:
        committee = await data.committee(key="test").demand(
            errors.ASFQuartException("Committee test not found", errorcode=404)
        )
        names = {user.asfuid: user.name for user in await data.user().all()}
    roster = sorted({*committee.committee_members, *committee.committers, *committee.release_managers})

    page = htm.Block()
    page.h1["Test committee roster"]
    table = htm.Block(htpy.table, classes=".table.table-sm")
    table.thead[htpy.tr[htpy.th["UID"], htpy.th["Name"], htpy.th["PMC member"], htpy.th["Release manager"]]]
    table.append(
        htpy.tbody[
            (
                htpy.tr[
                    htpy.td[uid],
                    htpy.td[names.get(uid) or ""],
                    htpy.td["Yes" if uid in committee.committee_members else "No"],
                    htpy.td["Yes" if uid in committee.release_managers else "No"],
                ]
                for uid in roster
            )
        ]
    )
    page.append(table.collect())
    page.h2["Add or update a person"]
    page.append(await form.render(model_cls=TestRosterSetForm, submit_label="Add or update"))
    page.h2["Remove a person"]
    page.append(
        await form.render(
            model_cls=TestRosterRemoveForm,
            submit_label="Remove",
            submit_classes="btn-danger",
            defaults={"uid": [(uid, uid) for uid in roster]},
        )
    )
    page.h2["Reset the roster"]
    page.append(
        await form.render(
            model_cls=TestRosterResetForm,
            submit_label="Reset to the pristine state",
            submit_classes="btn-danger",
        )
    )
    return await template.blank("Test committee roster", content=page.collect())


@admin.typed
async def test_roster_post(
    session: web.Committer, _test_roster: Literal["test-roster"], roster_form: TestRosterForm
) -> web.WerkzeugResponse:
    """
    URL: POST /test-roster

    Modify the test committee roster.
    """
    if not config.is_test_mode():
        return quart.abort(404)

    try:
        async with storage.write(session) as write:
            committee = write.as_committee_admin("test").committee
            match roster_form:
                case TestRosterSetForm(uid=uid, fullname=fullname, pmc=pmc):
                    await committee.roster_person_set(str(uid), fullname, pmc)
                    message = f"Set '{uid}' as a {'PMC member' if pmc else 'committer'}."
                case TestRosterRemoveForm(uid=uid):
                    await committee.roster_person_remove(str(uid))
                    message = f"Removed '{uid}' from the roster."
                case TestRosterResetForm():
                    await committee.roster_reset()
                    message = "Reset the roster to its pristine state."
    except storage.AccessError as e:
        return await session.redirect(test_roster_get, error=str(e))
    return await session.redirect(test_roster_get, success=message)


@admin.typed
async def toggle_view_get(_session: web.Committer, _toggle_view: Literal["toggle-view"]) -> str:
    """
    URL: GET /toggle-view

    Display the page with a button to toggle between admin and user views.
    """
    rendered_form = await form.render(
        model_cls=form.Empty,
        submit_label="Toggle view",
        empty=True,
        form_classes=".mb-4",
    )
    return await template.render("toggle-admin-view.html", empty_form=rendered_form)


@admin.typed
async def toggle_view_post(
    session: web.Committer, _toggle_view: Literal["toggle-view"], _form: form.Empty
) -> web.WerkzeugResponse:
    """
    URL: POST /toggle-view

    Toggle between admin and user views.
    """
    downgraded = not session.session.downgrade_admin_to_user
    await asfquart.APP.sessions.save(session.session, {"downgrade_admin_to_user": downgraded})
    quart.g.is_session_downgraded = downgraded

    message = "Viewing as regular user" if session.session.downgrade_admin_to_user else "Viewing as admin"
    await quart.flash(message, "success")
    referrer = quart.request.referrer
    if referrer and web.valid_url(referrer, quart.request.host):
        return quart.redirect(referrer)
    return quart.redirect("https://" + quart.request.host + "/")


@admin.typed
async def uncatalogued_file_post(
    session: web.Committer,
    _uncatalogued: Literal["uncatalogued"],
    _file: Literal["file"],
    file_form: UncataloguedFileForm,
) -> web.WerkzeugResponse:
    """
    URL: POST /uncatalogued/file

    File a name's uncatalogued releases under a project.
    """
    try:
        async with storage.write(session) as write:
            outcome = await uncatalogued.file(
                uncatalogued.AdminFiler(write.as_foundation_admin()),
                file_form.area,
                _blank_to_none(file_form.subproject),
                _blank_to_none(file_form.project_key),
                _blank_to_none(file_form.display_name),
            )
    except storage.AccessError as exc:
        await quart.flash(str(exc), "error")
        return await session.redirect(catalog_get, tab="uncatalogued")
    await quart.flash(outcome.message, "success" if outcome.done else "error")
    return await session.redirect(catalog_get, tab="uncatalogued")


@admin.typed
async def users_get(session: web.Committer, _users: Literal["users"], query_args: SessionsQuery) -> str:
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    return await _users_page(session, quart.request.args.get("tab", "browse-as"), query_args)


@admin.typed
async def users_post(
    session: web.Committer, _users: Literal["users"], users_form: UsersForm
) -> str | web.WerkzeugResponse:
    match users_form:
        case BrowseAsUserForm():
            return await _users_browse_as(session, users_form)
        case LdapLookupForm():
            return await _users_page(session, "ldap", SessionsQuery(), ldap_form=users_form)
        case NotifyPATOwnersForm():
            return await _users_notify_pat_owners(session, users_form)
        case RevokeUserTokensForm():
            return await _users_revoke_tokens(session, users_form)
        case RevokeAllTokensForm():
            return await _users_revoke_all_tokens(session)
        case RevokeUserSSHKeysForm():
            return await _users_revoke_ssh_keys(session, users_form)
        case RotateJwtKeyForm():
            return await _users_rotate_jwt(session)
        case CreateSystemTokenForm() | EditSystemTokenForm() | RevokeSystemTokenForm() | RotateSystemTokenForm():
            return await _users_system_token(session, users_form)


@admin.typed
async def validate_jwt_get(_session: web.Committer, _validate_jwt: Literal["validate-jwt"]) -> str:
    """
    URL: GET /validate-jwt
    """
    _require_non_production_mode()
    rendered_form = await form.render(
        model_cls=ValidateJwtForm,
        submit_label="Validate JWT",
        textarea_rows=8,
    )
    return await _validate_jwt_page(rendered_form, result=None)


@admin.typed
async def validate_jwt_post(
    _session: web.Committer, _validate_jwt: Literal["validate-jwt"], validate_form: ValidateJwtForm
) -> str:
    """
    URL: POST /validate-jwt
    """
    _require_non_production_mode()
    token = validate_form.token
    result: dict[str, Any] = {"token_length": len(token), "valid": False}

    try:
        result["header"] = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        result["header_error"] = f"{type(exc).__name__}: {exc}"

    try:
        # Decoding without verification is the point here, we show claims even when the signature fails
        # nosemgrep: python.jwt.security.unverified-jwt-decode.unverified-jwt-decode
        result["claims_unverified"] = jwt.decode(token, options={"verify_signature": False}, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        result["claims_unverified_error"] = f"{type(exc).__name__}: {exc}"

    try:
        # Project JWTs are refused by default, but this page should validate any ATR JWT
        result["claims_verified"] = await jwtoken.verify(token, allow_project=True)
        result["valid"] = True
    except Exception as exc:
        result["validation_error"] = {
            "type": type(exc).__name__,
            "message": str(exc),
        }

    rendered_form = await form.render(
        model_cls=ValidateJwtForm,
        submit_label="Validate JWT",
        textarea_rows=8,
        defaults={"token": token},
    )
    return await _validate_jwt_page(rendered_form, result=result)


def _audit_cutoff(days: int) -> str:
    since = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days)
    return since.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _audit_records(cutoff: str, logger: str, marker: bytes) -> Iterator[dict[str, Any]]:
    directory = paths.get_audit_log_dir().path
    for path in sorted(directory.glob("????-??-??.jsonl")):
        if path.stem < cutoff[:10]:
            continue
        with path.open("rb") as handle:
            for line in handle:
                if (marker not in line) or (not line.endswith(b"\n")):
                    continue
                record = json.loads(line)
                if (record["logger"] == logger) and (record["timestamp"] >= cutoff):
                    yield record


def _blank_to_none(value: str) -> str | None:
    value = value.strip()
    return value or None


async def _catalog_page(active_tab: str, query_args: web.PageQuery, release_filter: str) -> str:
    tab_items = [
        htm.Tab("update-committees", "Update", _catalog_committees_update_tab),
        htm.Tab("committee-changes", "Committee changes", _catalog_committee_changes_tab),
        htm.Tab("releases", "Current releases", lambda: _catalog_releases_tab(query_args, release_filter)),
        htm.Tab("admin", "Catalog admin", _catalog_admin_tab),
        htm.Tab("dist-rules", "Dist watcher rules", _catalog_dist_rules_tab),
        htm.Tab("uncatalogued", "Uncatalogued releases", _catalog_uncatalogued_tab),
        htm.Tab("reproducible-builds", "Reproducible builds", _catalog_reproducible_builds_tab),
        htm.Tab("rebuild", "Rebuild catalog", _catalog_rebuild_tab),
    ]
    page = htm.Block()
    page.h1["Catalog"]
    page.append(await htm.tabs(tab_items, active_key=active_tab, base_url=util.as_url(catalog_get)))
    return await template.render(
        "admin-blank.html",
        title="Catalog",
        content=page.collect(),
        javascripts=[util.static_url("js/src/uncatalogued-new-project.js")],
    )


async def _catalog_committee_changes_tab() -> htm.Element:
    changes = await asyncio.to_thread(_committee_changes, _audit_cutoff(_COMMITTEE_CHANGE_DAYS))
    block = htm.Block()
    block.h2["Committee changes"]
    block.p[
        "Podlings and PMCs that were established, graduated, renamed, retired or restored in the last"
        f" {_COMMITTEE_CHANGE_DAYS} days, newest first."
    ]
    if not changes:
        block.div(".alert.alert-info")["No committee changes were recorded in this period."]
        return block.collect()
    tbody = htm.Block(htm.tbody)
    for change in changes:
        event = change["event"]
        tbody.tr[
            htm.td[util.format_datetime(datetime.datetime.fromisoformat(change["timestamp"]))],
            htm.td[htm.code[event["committee_key"]]],
            _committee_change_cell(event),
            htm.td[event.get("admin_user_id", event["asf_uid"])],
        ]
    labels = ["Recorded (UTC)", "Committee", "Change", "By"]
    table = htm.table(".table.table-sm.table-striped.table-bordered.text-nowrap")[
        htm.thead[htm.tr[[htm.th[label] for label in labels]]], tbody.collect()
    ]
    block.append(htm.div(".table-responsive.atr-committee-changes-scroll")[table])
    return block.collect()


async def _catalog_committees_update(session: web.Committer) -> web.WerkzeugResponse:
    try:
        task = await tasks.metadata_update(session.asf_uid)
        await quart.flash(f"Metadata update task has been queued with ID {task.id}.", "success")
    except Exception as e:
        log.exception("Failed to queue metadata update task")
        await quart.flash(f"Failed to queue metadata update: {e!s}", "error")
    return await session.redirect(catalog_get, tab="update-committees")


async def _catalog_committees_update_tab() -> htm.Element:
    rendered_form = await form.render(
        model_cls=CommitteesUpdateForm,
        action=util.as_url(catalog_post, tab="update-committees"),
        submit_label="Update committees",
        empty=True,
        form_classes="",
    )
    block = htm.Block()
    block.h2["Update committees"]
    block.p[
        "Update PMC and podling information in the database from Whimsy and LDAP. "
        "This runs daily on its own; use this to bring forward the next run."
    ]
    block.append(
        htm.div(".alert.alert-warning", role="alert")[
            htm.p[htm.strong["Note:"], " This operation will update all committee information, including:"],
            htm.ul(".mb-0")[
                htm.li["PMC member lists and release manager assignments"],
                htm.li["Podling status and basic information"],
                htm.li["Committee and podling retirements"],
                htm.li["Mailing list addresses"],
            ],
            htm.p(".mb-0.mt-2")[
                "Existing projects are not touched, except that a podling's projects move with it when it is renamed "
                "or joins another PMC."
            ],
        ]
    )
    block.append(rendered_form)
    return block.collect()


async def _catalog_releases_tab(query_args: web.PageQuery, release_filter: str) -> htm.Element:
    # A release is "current" when it has at least one workflow revision; the
    # imported catalogue has none, so this is the line between the two surfaces
    conditions: list[sqlalchemy.ColumnElement[bool]] = [sql.latest_revision_number_query().is_not(None)]
    if release_filter:
        # SQLite LIKE is case insensitive for ASCII, and autoescape keeps % and _ literal
        release_key = sql.validate_instrumented_attribute(sql.Release.key)
        conditions.append(release_key.contains(release_filter, autoescape=True))
    async with db.session() as data:
        count_result = await data.execute(
            sqlalchemy.select(sqlalchemy.func.count()).select_from(sql.Release).where(*conditions)
        )
        count = count_result.scalar_one()
        releases = await (
            data.release(_project=True, _committee=True, _revisions=True)
            .where(*conditions)
            .order_by(sql.Release.key)
            .limit(query_args.limit)
            .offset(query_args.offset)
            .all()
        )
    now = datetime.datetime.now(datetime.UTC)
    release_rows = [_release_age_row(release, now) for release in releases]
    page = web.page_nav(query_args.offset, query_args.limit, count, len(releases))
    content = await template.render(
        "current-releases.html",
        release_rows=release_rows,
        release_as_url=mapping.release_as_url,
        count=count,
        limit=query_args.limit,
        page=page,
        release_filter=release_filter,
    )
    return htm.div[markupsafe.Markup(content)]


async def _catalog_reproducible_builds_tab() -> htm.Element:
    keys = await interaction.automated_release_signing_keys()
    keys.sort(
        key=lambda key: (
            -key.created.timestamp() if key.created else float("inf"),
            key.committee.display_name.casefold(),
            key.committee.key,
            key.fingerprint,
        )
    )
    committees: dict[str, list[interaction.AutomatedReleaseSigningKey]] = {}
    for key in keys:
        committees.setdefault(key.committee.key, []).append(key)
    bodies = [_catalog_reproducible_committee_rows(group) for group in committees.values()]
    if not bodies:
        bodies.append(htpy.tbody[htpy.tr[htpy.td(colspan="3")["No reproducible build signing keys recorded."]]])
    return htpy.div(".table-responsive")[
        htpy.table(".table.align-middle")[
            htpy.thead[
                htpy.tr[
                    htpy.th(scope="col")["Committee"],
                    htpy.th(scope="col")["Signing key"],
                    htpy.th(scope="col")["Primary key created (UTC)"],
                ]
            ],
            bodies,
        ]
    ]


def _catalog_reproducible_committee_rows(keys: list[interaction.AutomatedReleaseSigningKey]) -> htm.Element:
    rows = []
    for index, key in enumerate(keys):
        cells = []
        if index == 0:
            cells.append(
                htpy.th(scope="rowgroup", rowspan=str(len(keys)))[
                    htpy.a(href=util.as_url(get.committees.view, name=key.committee.key))[key.committee.display_name]
                ]
            )
        cells.extend(
            [
                htpy.td(".font-monospace.text-break")[
                    htpy.a(
                        href=util.as_url(get.keys.details, fingerprint=key.fingerprint),
                        title=key.fingerprint.upper(),
                    )[key.fingerprint[-16:].upper()]
                ],
                htpy.td(".text-nowrap")[
                    htpy.time(datetime=key.created.isoformat(), title=key.created.isoformat())[
                        key.created.astimezone(datetime.UTC).strftime("%Y-%m-%d")
                    ]
                    if key.created
                    else "Not recorded"
                ],
            ]
        )
        rows.append(htpy.tr[cells])
    return htpy.tbody[rows]


async def _catalog_committee_rebuild(session: web.Committer, committee_key: safe.CommitteeKey) -> web.WerkzeugResponse:
    try:
        async with db.session() as data:
            committee = await data.committee(key=str(committee_key)).get()
            if committee is None:
                await quart.flash(f"Committee {committee_key} not found.", "error")
                return await session.redirect(catalog_get, tab="rebuild")
            task = await catalog_site.queue_committee_regeneration(data, session.asf_uid, committee.key)
            await data.commit()
        await quart.flash(f"Catalog rebuild task for {committee.key} has been queued with ID {task.id}.", "success")
    except Exception as e:
        log.exception("Failed to queue catalog committee rebuild task")
        await quart.flash(f"Failed to queue catalog rebuild for {committee_key}: {e!s}", "error")
    return await session.redirect(catalog_get, tab="rebuild")


async def _catalog_site_rebuild(session: web.Committer) -> web.WerkzeugResponse:
    try:
        async with db.session() as data:
            task = await catalog_site.queue_full_regeneration(data, session.asf_uid)
            await data.commit()
        await quart.flash(f"Catalog site rebuild task has been queued with ID {task.id}.", "success")
    except Exception as e:
        log.exception("Failed to queue catalog site rebuild task")
        await quart.flash(f"Failed to queue catalog site rebuild: {e!s}", "error")
    return await session.redirect(catalog_get, tab="rebuild")


async def _catalog_rebuild_tab() -> htm.Element:
    async with db.session() as data:
        in_flight = await (
            data.task(
                task_type=sql.TaskType.CATALOG_SITE_GENERATE,
                status_in=[sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE],
            )
            .order_by(sql.Task.added)
            .all()
        )
        committees = await data.committee().all()

    rendered_form = await form.render(
        model_cls=CatalogSiteRebuildForm,
        action=util.as_url(catalog_post, tab="rebuild"),
        submit_label="Queue full rebuild",
    )
    # Sorted by the name shown, as on the catalog admin tab
    choices = sorted(
        ((committee.key, committee.name or committee.key) for committee in committees),
        key=lambda choice: choice[1].casefold(),
    )
    committee_form = await form.render(
        model_cls=CatalogCommitteeRebuildForm,
        action=util.as_url(catalog_post, tab="rebuild"),
        submit_label="Queue PMC rebuild",
        defaults={"committee_key": choices},
    )
    block = htm.Block()
    block.h2["Rebuild catalog"]
    block.p[
        "Catalogue changes refresh the affected pages on their own, so a full rebuild is only needed to"
        " populate a fresh deployment or to clear up after project renames, moves or deletions."
    ]
    block.append(_catalog_regeneration_status(in_flight))
    block.h3["Rebuild whole site"]
    block.p["Rewrites every page of the site."]
    block.append(rendered_form)
    block.h3["Rebuild one PMC"]
    block.p["Rewrites the pages of one PMC and all of its projects."]
    block.append(committee_form)
    return block.collect()


def _catalog_regeneration_status(in_flight: Sequence[sql.Task]) -> htm.Element:
    block = htm.Block()
    block.h3["Regeneration status"]
    if not in_flight:
        block.append(htm.div(".alert.alert-secondary", role="alert")["No regeneration is queued or running."])
        return block.collect()

    rows = []
    for task in in_flight:
        # A regeneration with a project only rewrites that project's subtree. Without one
        # it's a whole-site rebuild, unless its arguments name a committee
        committee_key = task.task_args.get("committee_key")
        if task.project_key is not None:
            scope = f"Project: {task.project_key}"
        elif committee_key is not None:
            scope = f"PMC: {committee_key}"
        else:
            scope = "Whole site"
        if task.status == sql.TaskStatus.ACTIVE:
            status_badge: htm.Element = htpy.span(".badge.bg-info")["Running"]
        else:
            status_badge = htpy.span(".badge.bg-secondary")["Queued"]
        rows.append(
            htpy.tr[
                htpy.td[scope],
                htpy.td[status_badge],
                htpy.td[util.format_datetime(task.added)],
                htpy.td[task.asf_uid],
            ]
        )
    block.append(
        htpy.table(".table.table-sm")[
            htpy.thead[
                htpy.tr[
                    htpy.th["Scope"],
                    htpy.th["Status"],
                    htpy.th["Queued"],
                    htpy.th["Requested by"],
                ]
            ],
            htpy.tbody[rows],
        ]
    )
    return block.collect()


async def _catalog_admin_tab() -> htm.Element:
    async with db.session() as data:
        committees = await data.committee().all()

    # Sorted by the name shown, so each letter's committees sit together, and the first
    # of each letter carries the anchor the letter links to
    labelled = sorted(
        ((committee.name or committee.key, committee) for committee in committees), key=lambda pair: pair[0].casefold()
    )
    letters: set[str] = set()
    items = []
    for label, committee in labelled:
        letter = label[:1].upper()
        anchor = None
        if (letter in string.ascii_uppercase) and (letter not in letters):
            letters.add(letter)
            anchor = f"letter-{letter.lower()}"
        items.append(htpy.li(".list-group-item", id=anchor)[htpy.a(href=f"/admin/catalog/{committee.key}")[label]])
    listing = htpy.ul(".list-group")[items]
    block = htm.Block()
    block.append(
        htm.div(".alert.alert-warning", role="alert")[
            "This is the published catalogue: releases imported from external sources, together with ATR"
            " releases that have finished their workflow. Releases still moving through ATR's workflow are"
            " managed under ",
            htm.a(".alert-link", href=util.as_url(catalog_get, tab="releases"))["Current releases"],
            ".",
        ]
    )
    block.h2["Committees"]
    block.p[
        "Choose a committee to review and correct its catalogued projects:"
        " archive, rename, or move projects between committees."
    ]
    block.append(_catalog_letter_nav(letters))
    block.append(listing)
    block.p(".mt-3")[htm.a(href="/admin/catalog/dump")["Dump full catalog contents"]]
    return block.collect()


def _catalog_letter_nav(letters: set[str]) -> htpy.Element:
    # Every letter is shown so the row never shifts, but only those with a committee link anywhere
    return htpy.nav(".d-flex.flex-wrap.gap-2.mb-3", {"aria-label": "Committees by letter"})[
        [
            htpy.a(href=f"#letter-{letter.lower()}")[letter]
            if (letter in letters)
            else htpy.span(".text-muted")[letter]
            for letter in string.ascii_uppercase
        ]
    ]


async def _catalog_dist_rules_tab() -> htm.Element:
    # Listing rules is a read, so we go through db.session() rather than opening a
    # foundation-admin write transaction; the add, toggle and delete forms post to
    # their own routes, which do the audited writes
    via = sql.validate_instrumented_attribute
    async with db.session() as data:
        rules = await data.dist_rule().order_by(via(sql.DistRule.kind), via(sql.DistRule.id)).all()

    action_rows = []
    for rule in rules:
        if rule.enabled:
            toggle = await form.render(
                model_cls=DistRuleActionForm,
                action=util.as_url(dist_rule_disable_post),
                form_classes=".mb-0.d-inline",
                submit_classes="btn-sm btn-outline-secondary",
                submit_label="Disable",
                defaults={"rule_id": rule.id},
                empty=True,
            )
        else:
            toggle = await form.render(
                model_cls=DistRuleActionForm,
                action=util.as_url(dist_rule_enable_post),
                form_classes=".mb-0.d-inline",
                submit_classes="btn-sm btn-outline-secondary",
                submit_label="Enable",
                defaults={"rule_id": rule.id},
                empty=True,
            )
        delete = await form.render(
            model_cls=DistRuleActionForm,
            action=util.as_url(dist_rule_delete_post),
            form_classes=".mb-0.d-inline.ms-1",
            submit_classes="btn-sm btn-outline-danger",
            submit_label="Delete",
            defaults={"rule_id": rule.id},
            empty=True,
            confirm="Delete this rule?",
        )
        action_rows.append((rule, toggle, delete))

    add_form = await form.render(
        model_cls=AddDistRuleForm,
        action=util.as_url(dist_rules_add_post),
        submit_label="Add rule",
    )

    block = htm.Block()
    block.h2["Dist watcher rules"]
    block.p[
        "The dist watcher reads these when it decomposes a dist.apache.org path into a project and version. "
        "Disable a rule to park it without losing its note; delete removes it for good."
    ]
    block.append(_dist_rules_table(action_rows))
    block.h3(".mt-4")["Add a rule"]
    block.append(_dist_rule_kinds_reference())
    block.append(add_form)
    return block.collect()


async def _catalog_uncatalogued_tab() -> htm.Element:
    block = htm.Block()
    block.h2["Uncatalogued releases"]
    block.p["Releases published to dist that match no project. File a name's releases under a project."]
    groups = await uncatalogued.groups()
    if not groups:
        block.p(".text-muted")["None waiting."]
        return block.collect()
    block.append(uncatalogued.table(groups, util.as_url(uncatalogued_file_post), {}, {}))
    return block.collect()


def _certificate_block_findings(
    certificate: sql.SigningCertificate, signing_keys: set[str], sharers: int
) -> list[tuple[str, str]]:
    fingerprint = certificate.fingerprint.lower()
    text = certificate.ascii_armored_key
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    findings = []
    if sharers:
        findings.append(("shared-text", f"Same text as {util.plural(sharers, 'other key')}"))
    try:
        keys, _ = openpgp.composed.SignedPublicKey.from_armor_many(text)
        uids = pgp.user_id_texts(text)
    except Exception as e:
        return [("unparseable", str(e)), *findings]
    shape = pgp.certificate_block_shape(keys, fingerprint)
    if shape != "single":
        findings.append((shape, f"{util.plural(len(keys), 'certificate')} in the text"))
    own = [key for key in keys if key.fingerprint.lower() == fingerprint]
    if len(own) == 1:
        findings.extend(_certificate_metadata_problems(certificate, own[0], uids, signing_keys))
    return findings


def _certificate_block_report(
    certificates: Sequence[sql.SigningCertificate], signing_keys: dict[str, set[str]]
) -> list[CertificateFinding]:
    findings = []
    texts = collections.Counter(certificate.ascii_armored_key for certificate in certificates)
    for certificate in certificates:
        fingerprint = certificate.fingerprint.lower()
        sharers = texts[certificate.ascii_armored_key] - 1
        findings.extend(
            CertificateFinding(kind, fingerprint, certificate.deleted is not None, detail)
            for kind, detail in _certificate_block_findings(certificate, signing_keys.get(fingerprint, set()), sharers)
        )
    return findings


def _certificate_metadata_problems(
    certificate: sql.SigningCertificate,
    key: openpgp.composed.SignedPublicKey,
    uids: list[str],
    signing_keys: set[str],
) -> list[tuple[str, str]]:
    problems = []
    if (certificate.primary_declared_uid is not None) and (certificate.primary_declared_uid not in uids):
        problems.append(("metadata", f"User ID {certificate.primary_declared_uid!r} is stored but isn't on the key"))
    latest = pgp.latest_self_signature_created_at(key)
    if (certificate.latest_self_signature is not None) and (certificate.latest_self_signature != latest):
        problems.append(
            ("metadata", f"Self-signature date stored as {certificate.latest_self_signature}, but {latest} on the key")
        )
    expected = {facts.fingerprint.lower() for facts in pgp.signing_key_facts(key)}
    if missing := sorted(expected - signing_keys):
        problems.append(("signing-keys", f"No rows for {', '.join(missing)}"))
    return problems


async def _check_certificate_blocks() -> tuple[int, list[CertificateFinding]]:
    via = sql.validate_instrumented_attribute
    async with db.session() as data:
        certificates = (await data.execute(sqlmodel.select(sql.SigningCertificate))).scalars().all()
        rows = await data.execute(
            sqlmodel.select(via(sql.SigningKey.certificate_fingerprint), via(sql.SigningKey.fingerprint))
        )
        signing_keys: dict[str, set[str]] = collections.defaultdict(set)
        for certificate_fingerprint, fingerprint in rows.all():
            signing_keys[certificate_fingerprint.lower()].add(fingerprint.lower())
    return len(certificates), await asyncio.to_thread(_certificate_block_report, certificates, signing_keys)


async def _check_keys(fix: bool = False) -> tuple[int, list[KeyOwnerFinding]]:
    email_uid_lookup = await cache.email_uid_view_or_live()
    findings = []
    async with db.session() as data:
        keys = await data.signing_certificate().all()
        for key in keys:
            uids = []
            if key.primary_declared_uid:
                uids.append(key.primary_declared_uid)
            if key.secondary_declared_uids:
                uids.extend(key.secondary_declared_uids)
            asf_uid = await util.asf_uid_from_uids(uids, email_uid_lookup, use_ldap=False)
            if asf_uid != key.apache_uid:
                kind = _check_keys_finding_kind(uids, key.apache_uid, asf_uid, email_uid_lookup)
                findings.append(KeyOwnerFinding(kind, key.fingerprint.lower(), key.apache_uid, asf_uid, uids))
            if fix:
                key.apache_uid = asf_uid
                await data.commit()
    return len(keys), findings


def _check_keys_finding_kind(
    uids: list[str], stored: str | None, detected: str | None, email_uid_lookup: cache.EmailUidLookup
) -> str:
    if stored is None:
        return "unowned"
    emails = [email for email in (util.email_from_uid(uid) for uid in uids) if email]
    if (f"{stored}@apache.org" in emails) or (stored in [email_uid_lookup.get(email) for email in emails]):
        return "named"
    if detected is None:
        return "unnamed"
    return "different"


def _committee_change_cell(event: dict[str, Any]) -> htm.Element:
    change = f"{'Podling' if event['is_podling'] else 'PMC'} {event['committee_change']}"
    if event["committee_change"] == "renamed":
        return htm.td[f"{change} to ", htm.code[event["destination"]]]
    if event["committee_change"] != "graduated":
        return htm.td[change]
    if event["destination"] is None:
        return htm.td[f"{change} as a PMC"]
    return htm.td[f"{change} and joined the ", htm.code[event["destination"]], " PMC"]


def _committee_changes(cutoff: str) -> list[dict[str, Any]]:
    return list(_audit_records(cutoff, "atr.storage.audit", b'"committee_change":'))[::-1]


async def _database_consistency_tab() -> htm.Element:
    async with db.session() as data:
        report = await validate.consistency(data)
    text = (
        "=== BROKEN ===\n"
        "\n"
        "DATABASE ONLY:\n"
        "\n"
        f"{chr(10).join(report.db_only or ['-'])}\n"
        "\n"
        "FILESYSTEM ONLY:\n"
        "\n"
        f"{chr(10).join(report.fs_only or ['-'])}\n"
        "\n"
        "\n"
        "== Okay ==\n"
        "\n"
        "Paired correctly:\n"
        "\n"
        f"{chr(10).join(report.paired or ['-'])}\n"
    )
    block = htm.Block()
    block.h2["Consistency"]
    block.p[
        "Compares the release directories recorded in the database with those on disk. Investigate the"
        " DATABASE ONLY and FILESYSTEM ONLY entries under BROKEN and repair them by hand. Okay lists the"
        " matched pairs, and a dash means none."
    ]
    block.pre[htm.code[text]]
    return block.collect()


async def _database_data_tab(model: str, query_args: DataQuery) -> htm.Element:
    """Browse all records in the database."""
    models_by_name = {model_class.__name__: model_class for model_class in _BROWSABLE_MODELS}
    if model not in models_by_name:
        raise errors.ASFQuartException(f"Model type '{model}' not found", 404)
    model_class = models_by_name[model]
    sensitive = _SENSITIVE_COLUMNS.get(model, frozenset())
    search = (query_args.search or "").strip()

    async with db.session() as data:
        # A plain select over the class, so every table can be browsed without its own
        # accessor. Soft-deleted rows show up too, which is what an admin wants when
        # eyeballing the raw database. The only filter is the search term, if there is one.
        count_statement = sqlalchemy.select(sqlalchemy.func.count()).select_from(model_class)
        statement = sqlmodel.select(model_class)
        if search:
            clause = _database_search_clause(model_class, sensitive, search)
            count_statement = count_statement.where(clause)
            statement = statement.where(clause)
        count_result = await data.execute(count_statement)
        count = count_result.scalar_one()
        query = db.Query(data, statement).order_by(*sqlalchemy.inspect(model_class).primary_key)
        records = await query.limit(query_args.limit).offset(query_args.offset).all()

        records_dict = [_record_to_dict(record, sensitive) for record in records]

        page = web.page_nav(query_args.offset, query_args.limit, count, len(records))
        content = await template.render(
            "data-browser.html",
            models=list(models_by_name.keys()),
            model=model,
            records=records_dict,
            count=count,
            limit=query_args.limit,
            page=page,
            search=search or None,
        )
        return htm.div[markupsafe.Markup(content)]


def _database_keys_check_certificate_row(finding: CertificateFinding) -> htpy.Element:
    return htpy.tr[
        _database_keys_check_key(finding.fingerprint, finding.deleted),
        htpy.td(".text-break")[finding.detail],
    ]


async def _database_keys_check_certificates() -> htm.Element:
    count, findings = await _check_certificate_blocks()
    block = htm.Block()
    block.h3(".mt-4")["Certificate blocks"]
    block.p[
        "ATR stores each OpenPGP key as a block of armored text. The block should hold one certificate and agree"
        " with the user ID, self-signature date, and signing key rows stored beside it. This check lists violations"
        " of any of those constraints."
    ]
    block.p[f"{util.plural(count, 'certificate block')} checked, {util.plural(len(findings), 'problem')} found."]
    for kind, (title, description) in strings.KEYS_CHECK_CERTIFICATE_FINDINGS.items():
        rows = [_database_keys_check_certificate_row(finding) for finding in findings if finding.kind == kind]
        if rows:
            block.append(_database_keys_check_group(title, description, ["Key", "Details"], rows))
    return block.collect()


def _database_keys_check_group(
    title: str, description: str, headers: list[str], rows: list[htpy.Element]
) -> htpy.Element:
    return htpy.div[
        htpy.h4(".mt-4.h5")[f"{title} ({len(rows)})"],
        htpy.p[description],
        htpy.div(".table-responsive")[
            htpy.table(".table.table-sm.align-middle")[
                htpy.thead[htpy.tr[[htpy.th(scope="col")[header] for header in headers]]],
                htpy.tbody[rows],
            ]
        ],
    ]


def _database_keys_check_key(fingerprint: str, deleted: bool) -> htpy.Element:
    link = htpy.a(href=util.as_url(get.keys.details, fingerprint=fingerprint), title=fingerprint.upper())[
        fingerprint[-16:].upper()
    ]
    badge = htpy.span(".badge.text-bg-secondary.ms-2")["Deleted"] if deleted else None
    return htpy.td(".font-monospace.text-nowrap")[link, badge]


def _database_keys_check_owner_row(finding: KeyOwnerFinding) -> htpy.Element:
    none = htpy.span(".text-muted")["None"]
    return htpy.tr[
        _database_keys_check_key(finding.fingerprint, False),
        htpy.td[finding.stored or none],
        htpy.td[finding.detected or none],
        htpy.td(".text-break")[[htpy.div[uid] for uid in finding.uids] or none],
    ]


async def _database_keys_check_owners() -> htm.Element:
    count, findings = await _check_keys()
    block = htm.Block()
    block.h3(".mt-4")["Key owners"]
    block.p[
        "Each key has an ASF account as its owner. This check works out the owner again from the key's user IDs:"
        " the first @apache.org address, or else an address that LDAP links to an account. It lists the keys where"
        " that differs from the owner in ATR. Not every listed key needs action, and each group says what to do."
    ]
    block.p[f"{util.plural(count, 'key')} checked, {len(findings)} listed."]
    headers = ["Key", "Owner in ATR", "Owner from user IDs", "User IDs"]
    for kind, (title, description) in strings.KEYS_CHECK_OWNER_FINDINGS.items():
        rows = [_database_keys_check_owner_row(finding) for finding in findings if finding.kind == kind]
        if rows:
            block.append(_database_keys_check_group(title, description, headers, rows))
    return block.collect()


async def _database_keys_check_tab() -> htm.Element:
    block = htm.Block()
    block.h2["Keys check"]
    block.p["These checks compare the stored OpenPGP keys with what ATR records about them."]
    for section in (_database_keys_check_owners, _database_keys_check_certificates):
        try:
            block.append(await section())
        except Exception as e:
            log.exception("Exception during key check:")
            block.p[f"Exception during key check: {e!s}"]
    return block.collect()


async def _database_page(active_tab: str, model: str, query_args: DataQuery) -> str:
    tab_items = [
        htm.Tab("data", "Data browser", lambda: _database_data_tab(model, query_args)),
        htm.Tab("consistency", "Consistency", _database_consistency_tab),
        htm.Tab("validation", "Validation", _database_validation_tab),
        htm.Tab("keys-check", "Keys check", _database_keys_check_tab),
        htm.Tab("update-keys", "Update keys", _database_update_keys_tab),
    ]
    page = htm.Block()
    page.h1["Database"]
    page.append(await htm.tabs(tab_items, active_key=active_tab, base_url=util.as_url(data)))
    return await template.render("admin-blank.html", title="Database", content=page.collect())


def _database_search_clause(
    model_class: type[sqlmodel.SQLModel], sensitive: frozenset[str], search: str
) -> sqlalchemy.ColumnElement[bool]:
    columns = _database_search_columns(model_class, sensitive)
    # "column:value" is an exact match on that one column, which can use an index. Anything
    # else, including a term whose colon doesn't follow a column name, is a substring
    # match against every searchable column.
    name, separator, value = search.partition(":")
    scoped = {column.name: column for column in columns}.get(name) if separator else None
    if scoped is not None:
        # Bound as a string whatever the column's type, so that enum and datetime columns
        # compare against their stored text and never see a value they'd refuse to bind
        return scoped == sqlalchemy.literal(value.strip(), sqlalchemy.String())
    # SQLite's LIKE can't use an index with a leading wildcard, so this scans the table.
    # That's a fraction of a second on the largest tables, which is fine for an admin page.
    return sqlalchemy.or_(
        *(sqlalchemy.cast(column, sqlalchemy.String).contains(search, autoescape=True) for column in columns)
    )


def _database_search_columns(
    model_class: type[sqlmodel.SQLModel], sensitive: frozenset[str]
) -> list[sqlalchemy.Column[Any]]:
    return [
        c
        for c in sqlalchemy.inspect(model_class).columns
        if isinstance(c, sqlalchemy.Column) and c.name not in sensitive
    ]


async def _database_update_keys_tab() -> htm.Element:
    # TODO: All known file paths should be constants
    log_path = pathlib.Path(config.get().STATE_DIR) / "logs" / "keys-import.log"
    if not await aiofiles.os.path.exists(log_path):
        previous_output = None
    else:
        async with aiofiles.open(log_path) as f:
            previous_output = await f.read()
    block = htm.Block()
    block.h2["Update keys"]
    block.p["Update keys in the database from remote data sources."]
    block.append(
        htm.div(".alert.alert-warning", role="alert")[
            htm.strong["Note:"], " This operation will update all keys from remote KEYS files."
        ]
    )
    if _keys_update_gated():
        block.append(
            htm.div(".alert.alert-warning", role="alert")[
                htm.strong["Unavailable:"],
                " ATR publishes to the release area, ",
                htm.code[config.get().SVN_DIST_PUBLIC_URL],
                ". Updating keys re-imports every committee's canonical KEYS file and republishes it, which"
                " would overwrite every committee's own file there, so this operation is disabled on this"
                " instance.",
            ]
        )
    else:
        block.append(
            await form.render(
                model_cls=UpdateKeysForm,
                action=util.as_url(data_post, tab="update-keys"),
                submit_label="Update keys",
                submit_classes="btn-danger",
            )
        )
    if previous_output:
        block.h3["Previous output"]
        block.pre[previous_output]
    return block.collect()


async def _database_validation_tab() -> htm.Element:
    async with db.session() as data:
        divergences = [d async for d in validate.everything(data)]

    content = await template.render("validation.html", divergences=divergences)
    return htm.div[markupsafe.Markup(content)]


async def _delete_releases(session: web.Committer, releases_to_delete: list[str]) -> None:
    success_count = 0
    fail_count = 0
    error_messages = []

    for release_key in releases_to_delete:
        try:
            async with db.session() as data:
                release = await data.release(key=release_key, _project=True).demand(
                    RuntimeError(f"Release {release_key} not found")
                )
            async with storage.write(session) as write:
                wafa = write.as_foundation_admin()
                error = await wafa.release.delete(release.safe_project_key, release.safe_version_key)
                # Ensure that deletion errors are reported to the user
                if error is not None:
                    raise RuntimeError(error)
            success_count += 1
        except errors.ASFQuartException as e:
            log.error(f"Error deleting release {release_key}: {e}")
            fail_count += 1
            error_messages.append(f"{release_key}: {e}")
        except Exception as e:
            log.exception(f"Unexpected error deleting release {release_key}:")
            fail_count += 1
            error_messages.append(f"{release_key}: Unexpected error ({e})")

    if success_count > 0:
        await quart.flash(f"Successfully deleted {util.plural(success_count, 'release')}.", "success")
    if fail_count > 0:
        errors_str = "\n".join(error_messages)
        await quart.flash(f"Failed to delete {util.plural(fail_count, 'release')}:\n{errors_str}", "error")


async def _dist_rule_action_confirm_page(
    title: str, changes: list[dist_rules.Change], action: str, rule_id: int
) -> str:
    confirm = await form.render(
        model_cls=DistRuleActionForm,
        action=action,
        submit_label="Continue",
        cancel_url=util.as_url(catalog_get, tab="dist-rules"),
        defaults={"rule_id": rule_id, "confirmed": True},
    )
    return await _dist_rule_confirm_page(title, changes, confirm)


async def _dist_rule_add(
    session: web.Committer, values: AddDistRuleForm | AddDistRuleConfirmForm
) -> web.WerkzeugResponse:
    # The confirm page carries the add form's values in hidden fields, so they're checked again here
    error = _dist_rule_validation_error(values)
    if error is not None:
        await quart.flash(error, "error")
        return await session.redirect(catalog_get, tab="dist-rules")
    async with storage.write(session) as write:
        try:
            await write.as_foundation_admin().dist_rule.add(
                kind=values.kind,
                committee=_blank_to_none(values.committee),
                subproject=_blank_to_none(values.subproject),
                pattern=_blank_to_none(values.pattern),
                target=_blank_to_none(values.target),
                note=_blank_to_none(values.note),
            )
        except storage.AccessError as exc:
            await quart.flash(str(exc), "error")
            return await session.redirect(catalog_get, tab="dist-rules")
    await quart.flash("Added the rule.", "success")
    return await session.redirect(catalog_get, tab="dist-rules")


def _dist_rule_cell(value: str | None) -> htm.Element:
    if value:
        return htpy.span[value]
    return htpy.span(".text-muted")["—"]


async def _dist_rule_changes_adding(proposed: dist_rules.Row) -> list[dist_rules.Change]:
    async with db.session() as data:
        rules = await data.dist_rule(enabled=True).all()
        return await dist_rules.changes(data, [*(dist_rules.as_row(rule) for rule in rules), proposed])


async def _dist_rule_changes_setting(rule_id: int, enabled: bool) -> list[dist_rules.Change]:
    # The rules in force with one rule switched on or off. Deleting a rule leaves them as
    # disabling it does
    async with db.session() as data:
        rules = [rule for rule in await data.dist_rule(enabled=True).all() if rule.id != rule_id]
        if enabled:
            rules.append(
                await data.dist_rule(id=rule_id).demand(exceptions.NotFound(f"Dist rule {rule_id} not found."))
            )
        return await dist_rules.changes(data, [dist_rules.as_row(rule) for rule in rules])


def _dist_rule_changes_table(changes: list[dist_rules.Change]) -> htm.Element:
    shown = changes[:_DIST_RULE_CHANGES_SHOWN]
    table = htpy.table(".table.table-sm.small")[
        htpy.thead[htpy.tr[htpy.th["Path"], htpy.th["Read now as"], htpy.th["Read after as"]]],
        htpy.tbody[
            [
                htpy.tr[
                    htpy.td[htpy.code[change.path.removeprefix(dist.RELEASE_PREFIX)]],
                    htpy.td[_dist_rule_reading(change.before)],
                    htpy.td[_dist_rule_reading(change.after)],
                ]
                for change in shown
            ]
        ],
    ]
    if len(changes) <= len(shown):
        return table
    return htpy.div[table, htpy.p(".text-muted")[f"And {len(changes) - len(shown)} more."]]


async def _dist_rule_confirm_page(title: str, changes: list[dist_rules.Change], confirm: htm.Element) -> str:
    page = htm.Block()
    page.h1[title]
    page.p[
        f"This changes how the dist watcher reads {util.plural(len(changes), 'dist path')} ATR knows: "
        "catalogued artifacts, and files of releases waiting to be filed. "
        "Continue only if each of these is meant to change."
    ]
    page.append(_dist_rule_changes_table(changes))
    page.append(confirm)
    return await template.render("admin-blank.html", title=title, content=page.collect())


def _dist_rule_kinds_reference() -> htm.Element:
    # A glossary so the Kind dropdown's bare enum names have a plain meaning to hand while adding a rule
    rows: list[htm.Element] = []
    for kind in sql.DistRuleKind:
        rows.append(htpy.dt[htpy.code[str(kind)]])
        rows.append(htpy.dd(".text-muted")[strings.DIST_RULE_KIND_DESCRIPTIONS.get(str(kind), "")])
    return htpy.details(".mb-3.small")[
        htpy.summary["What the rule kinds mean"],
        htpy.dl(".mt-2.mb-0")[rows],
    ]


def _dist_rule_reading(reading: dist_rules.Reading | None) -> htm.Element:
    if reading is None:
        return htpy.span(".text-muted")["Not part of a release"]
    decomposed = reading.decomposed
    name = f"{reading.area}/{decomposed.subproject}" if decomposed.subproject else reading.area
    version = decomposed.written_version or decomposed.version or "no version"
    target = f", remapped to {reading.target}" if reading.target else ""
    return htpy.span[f"{name} {version}", htpy.span(".text-muted")[f" (version from {decomposed.source}{target})"]]


def _dist_rule_validation_error(values: AddDistRuleForm | AddDistRuleConfirmForm) -> str | None:
    # A project remap rewrites a committee/subproject to a target; the rest key on a pattern. A
    # committee bucket also names the committee it's scoped to
    if values.kind is sql.DistRuleKind.PROJECT_REMAP:
        if not values.committee.strip():
            return "A project remap needs a committee."
        if not values.target.strip():
            return "A project remap needs a target project key."
        return None
    if values.kind is sql.DistRuleKind.COMMITTEE_BUCKET:
        if not values.committee.strip():
            return "A committee bucket needs a committee."
        if not values.pattern.strip():
            return "A committee bucket needs a pattern."
        return None
    if not values.pattern.strip():
        return "This rule kind needs a pattern."
    return None


def _dist_rules_table(action_rows: list[tuple[sql.DistRule, htm.Element, htm.Element]]) -> htpy.Element:
    by_kind: dict[str, list[tuple[sql.DistRule, htm.Element, htm.Element]]] = {}
    for rule, toggle, delete in action_rows:
        by_kind.setdefault(str(rule.kind), []).append((rule, toggle, delete))

    sections: list[htm.Element] = []
    for kind in sorted(by_kind):
        sections.append(htpy.h3(".mt-4.h5")[kind])
        description = strings.DIST_RULE_KIND_DESCRIPTIONS.get(kind)
        if description is not None:
            sections.append(htpy.p(".text-muted.small.mb-2")[description])
        sections.append(
            htpy.table(".table.table-sm")[
                htpy.thead[
                    htpy.tr[
                        htpy.th["Committee"],
                        htpy.th["Subproject"],
                        htpy.th["Pattern"],
                        htpy.th["Target"],
                        htpy.th["Note"],
                        htpy.th["Enabled"],
                        htpy.th["Actions"],
                    ]
                ],
                htpy.tbody[
                    [
                        htpy.tr[
                            htpy.td[_dist_rule_cell(rule.committee)],
                            htpy.td[_dist_rule_cell(rule.subproject)],
                            htpy.td[_dist_rule_cell(rule.pattern)],
                            htpy.td[_dist_rule_cell(rule.target)],
                            htpy.td[_dist_rule_cell(rule.note)],
                            htpy.td["Yes" if rule.enabled else "No"],
                            htpy.td[toggle, delete],
                        ]
                        for rule, toggle, delete in by_kind[kind]
                    ]
                ],
            ]
        )
    return htpy.div[sections]


def _distribution_import_split(
    project_key: str, pairs: list[tuple[str, str]], expected: Sequence[sql.ExpectedDistribution]
) -> tuple[list[str], list[str], list[str]]:
    maven = sql.DistributionPlatform.MAVEN
    already_keys = {(row.owner_namespace, row.package) for row in expected if row.platform == maven}
    new_purls: list[str] = []
    already: list[str] = []
    unrecordable: list[str] = []
    for group_id, artifact_id in pairs:
        row = sql.ExpectedDistribution(
            project_key=project_key, platform=maven, owner_namespace=group_id, package=artifact_id
        )
        text = f"{purl.expected(row) or f'{group_id}:{artifact_id}'}@{{{{VERSION}}}}"
        if (group_id, artifact_id) in already_keys:
            already.append(text)
            continue
        try:
            safe.OwnerNamespace(group_id)
            safe.PackageName(artifact_id)
        except ValueError:
            unrecordable.append(text)
            continue
        new_purls.append(text)
    return new_purls, already, unrecordable


def _embargo_denials(cutoff: str) -> tuple[list[dict[str, Any]], int]:
    denials: collections.deque[dict[str, Any]] = collections.deque(maxlen=_EMBARGO_DENIAL_LIMIT)
    total = 0
    for record in _audit_records(cutoff, "atr.auth", b'"event":"embargo_denied"'):
        if record["event"].get("event") == "embargo_denied":
            denials.append(record)
            total += 1
    return list(reversed(denials)), total


async def _fetch_ongoing_tasks(
    _session: web.Committer,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision: safe.RevisionNumber,
) -> web.QuartResponse:
    try:
        ongoing = await interaction.tasks_ongoing(project_key, version_key, revision)
        return web.TextResponse(str(ongoing))
    except Exception:
        log.exception(f"Error fetching ongoing task count for {project_key!s} {version_key!s} rev {revision!s}:")
        return web.TextResponse("")


def _format_exception_location(exc: BaseException) -> str:
    tb = exc.__traceback__
    last_tb = None
    while tb is not None:
        last_tb = tb
        tb = tb.tb_next
    if last_tb is None:
        return f"{type(exc).__name__}: {exc}"
    frame = last_tb.tb_frame
    filename = pathlib.Path(frame.f_code.co_filename).name
    lineno = last_tb.tb_lineno
    func = frame.f_code.co_name
    return f"{type(exc).__name__} at {filename}:{lineno} in {func}: {exc}"


def _keys_update_gated() -> bool:
    return util.svn_publish_target() is util.SvnPublishTarget.RELEASE


def _record_to_dict(record: Any, sensitive: frozenset[str]) -> dict[str, Any]:
    if hasattr(record, "dict"):
        record_dict = record.dict()
    else:
        # Fallback for anything without a dict() method, keeping public columns only
        record_dict = {key: getattr(record, key) for key in record.__dict__ if not key.startswith("_")}
    for column in sensitive:
        if column in record_dict:
            record_dict[column] = _redact(record_dict[column])
    return record_dict


def _redact(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    if len(value) <= _REDACTION_VISIBLE_PREFIX:
        return "..."
    return f"{value[:_REDACTION_VISIBLE_PREFIX]}..."


def _release_age_row(release: sql.Release, now: datetime.datetime) -> ReleaseAgeRow:
    age = now - release.created
    inactive_days = release.days_since_active
    return ReleaseAgeRow(
        release=release,
        age_label=util.plural(age.days, "day"),
        age_bold=age > _MAXIMUM_PERMITTED_AGE_DAYS,
        inactive_label=util.plural(inactive_days, "day"),
        inactive_bold=inactive_days > _MAXIMUM_PERMITTED_AGE_DAYS.days,
    )


def _require_non_production_mode() -> None:
    if config.is_production_mode():
        quart.abort(404)


async def _system_banner_restore(session: web.Committer, restore_form: RestoreBannerForm) -> web.WerkzeugResponse:
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        row = await wafa.banner.restore(restore_form.banner_id)
    cache.banner_refresh(row.markdown, row.level)
    await quart.flash("Restored the banner.", "success")
    return await session.redirect(system_get, tab="banner")


async def _system_banner_set(session: web.Committer, edit_form: EditBannerForm) -> web.WerkzeugResponse:
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        row = await wafa.banner.set_current(edit_form.banner_markdown, sql.BannerLevel(edit_form.banner_level.value))
    cache.banner_refresh(row.markdown, row.level)
    message = "Updated the banner." if row.markdown else "Cleared the banner."
    await quart.flash(message, "success")
    return await session.redirect(system_get, tab="banner")


async def _system_banner_tab(session: web.Committer) -> htm.Element:
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        latest, history = await wafa.banner.latest_and_history()
    current_markdown = latest.markdown if (latest is not None) else ""
    current_level = latest.level if (latest is not None) else sql.BannerLevel.INFO
    action = util.as_url(system_post, tab="banner")
    edit_form = await form.render(
        model_cls=EditBannerForm,
        action=action,
        submit_label="Save banner",
        defaults={"banner_markdown": current_markdown, "banner_level": current_level},
        textarea_rows=4,
    )
    restore_rows = []
    for row in history:
        restore_form = await form.render(
            model_cls=RestoreBannerForm,
            action=action,
            form_classes=".mb-0",
            submit_classes="btn-sm btn-outline-secondary",
            submit_label="Restore",
            defaults={"banner_id": row.id},
            empty=True,
        )
        restore_rows.append((row, restore_form))

    page = htm.Block()
    page.h2["Site banner"]
    page.p["Set the banner shown at the top of every page. The content is Markdown, and raw HTML is stripped."]
    if not current_markdown.strip():
        page.p[htpy.em["There is currently no banner."]]
    page.append(edit_form)
    if restore_rows:
        page.h3(".mt-4")["History"]
        page.append(_banner_history_table(restore_rows))
    return page.collect()


async def _system_configuration_tab() -> htm.Element:

    sensitive_config_patterns = ("_PASSWORD", "_KEY", "_TOKEN", "_SECRET")

    conf = config.get()
    values: list[str] = []
    for name in dir(conf):
        if name.startswith("_"):
            continue
        try:
            val = getattr(conf, name)
        except Exception as exc:
            val = log.python_repr(f"error: {exc}")
        if any(pattern in name for pattern in sensitive_config_patterns):
            val = log.python_repr("redacted")
        if callable(val):
            continue
        values.append(f"{name}={val}")

    values.sort()
    block = htm.Block()
    block.h2["Configuration"]
    block.pre[htm.code["\n".join(values)]]
    block.h3(".mt-4")["Presentations vote shortcuts"]
    block.append(
        await form.render(
            model_cls=PresentationsVoteBypassForm,
            action=util.as_url(system_post, tab="configuration"),
            submit_label="Save presentations setting",
            defaults={"enabled": conf.PRESENTATIONS_VOTE_RESOLUTION_BYPASS},
        )
    )
    return block.collect()


async def _system_distribution_import_tab() -> htm.Element:
    async with db.session() as data:
        projects = await data.project(status=sql.ProjectStatus.ACTIVE, _committee=True).all()
    by_committee: dict[str, list[sql.Project]] = {}
    for project in projects:
        name = project.committee.display_name if project.committee else (project.committee_key or "No PMC")
        by_committee.setdefault(name, []).append(project)
    project_select = htpy.select(".form-select", name="project_key", id="project_key", required=True)[
        htpy.option(value="", disabled=True, selected=True)["Choose a project"],
        [
            htpy.optgroup(label=name)[
                [
                    htpy.option(value=project.key)[project.display_name]
                    for project in sorted(members, key=lambda project: project.display_name.casefold())
                ]
            ]
            for name, members in sorted(by_committee.items(), key=lambda item: item[0].casefold())
        ],
    ]
    block = htm.Block()
    block.p[
        "Search repository.apache.org for the Maven artifacts in a groupId at a given version, then choose"
        " which ones a project's releases are expected to have."
    ]
    block.append(
        await form.render(
            model_cls=DistributionImportForm,
            action=util.as_url(distributions_import_post),
            submit_label="Search",
            custom={"project_key": project_select},
        )
    )
    return block.collect()


async def _system_page(session: web.Committer, query_args: SystemQuery) -> str:
    tab_items = [
        htm.Tab("banner", "Site banner", lambda: _system_banner_tab(session)),
        htm.Tab("configuration", "Configuration", _system_configuration_tab),
        htm.Tab("test-message", "Test message", lambda: _system_test_message_tab(session)),
        htm.Tab("performance", "Performance", _system_performance_tab),
        htm.Tab("quotas", "Quotas", _system_quotas_tab),
        htm.Tab("distribution-import", "Distribution import", _system_distribution_import_tab),
        htm.Tab("tasks", "Recent tasks", lambda: _system_tasks_tab(query_args.minutes)),
    ]
    page = htm.Block()
    page.h1["System"]
    page.append(await htm.tabs(tab_items, active_key=query_args.tab, base_url=util.as_url(system_get)))
    return await template.render("admin-blank.html", title="System", content=page.collect())


async def _system_performance_tab() -> htm.Element:
    # Read and parse the performance log file
    log_path = pathlib.Path(config.get().PERFORMANCE_LOG_FILE)
    # # Show current working directory and its files
    # cwd = await asyncio.to_thread(Path.cwd)
    # await asyncio.to_thread(APP.logger.info, "Current working directory: %s", cwd)
    # iterable = await asyncio.to_thread(cwd.iterdir)
    # files = list(iterable)
    # await asyncio.to_thread(APP.logger.info, "Files in current directory: %s", files)
    if not await aiofiles.os.path.exists(log_path):
        content = await template.render("performance.html", stats=None)
        return htm.div[markupsafe.Markup(content)]

    # Parse the log file and collect statistics
    stats = collections.defaultdict(list)
    async with aiofiles.open(log_path) as f:
        async for line in f:
            try:
                _, _, _, methods, path, func, _, sync_ms, async_ms, total_ms = line.strip().split(" ")
                stats[path].append(
                    {
                        "methods": methods,
                        "function": func,
                        "sync_ms": int(sync_ms),
                        "async_ms": int(async_ms),
                        "total_ms": int(total_ms),
                        "timestamp": line.split(" - ")[0],
                    }
                )
            except ValueError, IndexError:
                log.error(f"Error parsing line: {line}")
                continue

    # Calculate summary statistics for each route
    summary = {}
    for path, timings in stats.items():
        total_times = [int(str(t["total_ms"])) for t in timings]
        sync_times = [int(str(t["sync_ms"])) for t in timings]
        async_times = [int(str(t["async_ms"])) for t in timings]

        summary[path] = {
            "count": len(timings),
            "methods": timings[0]["methods"],
            "function": timings[0]["function"],
            "total": {
                "mean": statistics.mean(total_times),
                "median": statistics.median(total_times),
                "min": min(total_times),
                "max": max(total_times),
                "stdev": statistics.stdev(total_times) if (len(total_times) > 1) else 0,
            },
            "sync": {
                "mean": statistics.mean(sync_times),
                "median": statistics.median(sync_times),
                "min": min(sync_times),
                "max": max(sync_times),
            },
            "async": {
                "mean": statistics.mean(async_times),
                "median": statistics.median(async_times),
                "min": min(async_times),
                "max": max(async_times),
            },
            "last_timestamp": timings[-1]["timestamp"],
        }

    # Sort routes by average total time, descending
    def one_total_mean(x: tuple[str, dict]) -> float:
        return x[1]["total"]["mean"]

    sorted_summary = dict(sorted(summary.items(), key=one_total_mean, reverse=True))
    content = await template.render("performance.html", stats=sorted_summary)
    return htm.div[markupsafe.Markup(content)]


async def _system_presentations_vote_bypass(
    session: web.Committer, bypass_form: PresentationsVoteBypassForm
) -> web.WerkzeugResponse:
    async with storage.write(session) as write:
        write.as_foundation_admin().vote.presentations_bypass_set(bypass_form.enabled)
    state = "enabled" if bypass_form.enabled else "disabled"
    await quart.flash(f"Presentations vote shortcuts are {state}.", "success")
    return await session.redirect(system_get, tab="configuration")


def _system_quota_cell(used: int, limit: int, is_size: bool) -> htpy.Element:
    if is_size:
        text = f"{_system_quota_size(used)} of {_system_quota_size(limit)} ({used / limit:.0%})"
    else:
        text = f"{used:,} of {limit:,} ({used / limit:.0%})"
    # The browser colours a meter by where its value falls against low and high, with zero as the best
    return htpy.td[
        htpy.meter(
            ".w-100", value=str(used), max=str(limit), low=str(limit // 2), high=str(limit * 4 // 5), optimum="0"
        )[text],
        htpy.div(".small.text-muted")[text],
    ]


async def _system_quota_rows(data: db.Session, projects: Sequence[sql.Project]) -> list[QuotaUsageRow]:
    """Return a row for each project with a release in progress or a limit of its own, closest to a limit first."""
    held = await interaction.project_bytes_in_progress_by_project(data)
    counts = await interaction.releases_in_progress_count_by_project(data)
    largest: dict[str, int] = {}
    most_files: dict[str, int] = {}
    for project_key, size, files in await interaction.release_sizes_in_progress(data):
        largest[project_key] = max(size, largest.get(project_key, 0))
        most_files[project_key] = max(files, most_files.get(project_key, 0))

    rows: list[QuotaUsageRow] = []
    for project in projects:
        limits = quota.limits_for(project)
        is_overridden = limits != quota.DEFAULT_LIMITS
        if (project.key not in counts) and (not is_overridden):
            continue
        usage = [
            (held.get(project.key, 0), limits.project_bytes, True),
            (counts.get(project.key, 0), limits.project_releases, False),
            (largest.get(project.key, 0), limits.release_bytes, True),
            (most_files.get(project.key, 0), limits.release_files, False),
        ]
        closest = max(used / limit for used, limit, _ in usage)
        cells = [_system_quota_cell(used, limit, is_size) for used, limit, is_size in usage]
        rows.append(QuotaUsageRow(closest, project.name or project.key, project.key, is_overridden, cells))
    return sorted(rows, key=lambda row: (-row.closest, row.name.casefold()))


def _system_quota_size(size: int) -> str:
    for unit, scale in (("GiB", _GIB), ("MiB", 1024 * 1024), ("KiB", 1024)):
        if size >= scale:
            return f"{size / scale:,.1f} {unit}"
    return f"{size:,} bytes"


async def _system_quotas_tab() -> htm.Element:
    async with db.session() as data:
        projects = await data.project().all()
        rows = await _system_quota_rows(data, projects)
    storage_usage = await aioshutil.disk_usage(paths.get_tmp_dir().path)
    choices = sorted(
        (
            (project.key, project.name or project.key)
            for project in projects
            if project.status == sql.ProjectStatus.ACTIVE
        ),
        key=lambda choice: choice[1].casefold(),
    )
    block = htm.Block()
    block.h2["Server"]
    used = storage_usage.total - storage_usage.free
    # Red once the free space is under the floor, where new files are refused
    floor = max(storage_usage.total - config.get().MIN_FREE_SPACE, 0)
    storage_text = (
        f"{_system_quota_size(used)} used of {_system_quota_size(storage_usage.total)} on the server,"
        f" leaving {_system_quota_size(storage_usage.free)} free."
        f" New files are refused below {_system_quota_size(config.get().MIN_FREE_SPACE)} free."
    )
    block.append(
        htpy.meter(
            ".w-100",
            value=str(used),
            max=str(storage_usage.total),
            low=str(floor * 4 // 5),
            high=str(floor),
            optimum="0",
        )[storage_text]
    )
    block.p(".small.text-muted")[storage_text]
    block.h2["Project"]
    block.append(
        htpy.form(".row.g-2.align-items-center.mb-3", method="get", action=util.as_url(quotas_get))[
            htpy.div(".col-auto")[
                htpy.select(".form-select", name="project", required=True, aria_label="Project")[
                    htpy.option(value="", disabled=True, selected=True)["Choose a project"],
                    [htpy.option(value=key)[name] for key, name in choices],
                ]
            ],
            htpy.div(".col-auto")[htpy.button(".btn.btn-primary", type="submit")["Edit quotas"]],
        ]
    )
    if not rows:
        block.p["No project has a release in progress."]
        return block.collect()
    block.append(
        htpy.table(".table")[
            htpy.thead[
                htpy.tr[
                    htpy.th["Project"],
                    htpy.th["Size in progress"],
                    htpy.th["Releases in progress"],
                    htpy.th["Largest release"],
                    htpy.th["Most files in a release"],
                    htpy.th["Actions"],
                ]
            ],
            htpy.tbody[
                [
                    htpy.tr[
                        htpy.td[
                            htpy.div[row.name],
                            htpy.span(".badge.text-bg-secondary")["Overridden"] if row.is_overridden else None,
                        ],
                        row.cells,
                        htpy.td[
                            htpy.a(
                                ".btn.btn-sm.btn-outline-primary", href=util.as_url(quotas_get, project=row.project_key)
                            )["Edit quotas"]
                        ],
                    ]
                    for row in rows
                ]
            ],
        ]
    )
    return block.collect()


async def _system_tasks_tab(minutes: int) -> htm.Element:
    if minutes < 1:
        minutes = 1
    if minutes > 1440:
        minutes = 1440

    via = sql.validate_instrumented_attribute
    now = datetime.datetime.now(datetime.UTC)
    cutoff = now - datetime.timedelta(minutes=minutes)
    when_column = sqlalchemy.func.coalesce(via(sql.Task.started), via(sql.Task.scheduled), via(sql.Task.added))

    async with db.session() as data:
        statement = (
            sqlmodel.select(sql.Task)
            .where(
                # Recurring tasks are added well before they're due, so check scheduled as well
                # Always show active tasks since they're running now!
                sqlalchemy.or_(
                    via(sql.Task.added) >= cutoff,
                    via(sql.Task.scheduled) >= cutoff,
                    via(sql.Task.status) == sql.TaskStatus.ACTIVE,
                ),
                sqlalchemy.or_(sqlalchemy.not_(via(sql.Task.scheduled) > now), via(sql.Task.scheduled).is_(None)),
            )
            # Sort on when the task ran, or when it was due if it hasn't started yet
            # Within the same minute, active comes before queued, which comes before anything finished
            .order_by(
                sqlalchemy.func.strftime("%Y-%m-%d %H:%M", when_column).desc(),
                sqlalchemy.case(
                    (via(sql.Task.status) == sql.TaskStatus.ACTIVE, 0),
                    (via(sql.Task.status) == sql.TaskStatus.QUEUED, 1),
                    else_=2,
                ),
                when_column.desc(),
                via(sql.Task.id).desc(),
            )
        )
        recent_tasks = (await data.execute(statement)).scalars().all()
        scheduled_stmt = (
            sqlmodel.select(sql.Task)
            .where(via(sql.Task.scheduled) > now, via(sql.Task.status) == sql.TaskStatus.QUEUED)
            .order_by(via(sql.Task.scheduled).asc())
        )
        scheduled_tasks = (await data.execute(scheduled_stmt)).scalars().all()

    page = htm.Block()
    page.h2[f"Tasks from the last {util.plural(minutes, 'minute')}"]
    periods = [(5, "5 minutes"), (60, "1 hour"), (360, "6 hours"), (1440, "24 hours")]
    links = [htm.a(href=util.as_url(system_get, tab="tasks", minutes=value))[label] for value, label in periods]
    page.p["Show the last ", links[0], ", ", links[1], ", ", links[2], " or ", links[3], "."]
    page.p[f"Found {util.plural(len(recent_tasks), 'task')}"]

    if recent_tasks:
        table = htm.Block(htpy.table, classes=".table.table-sm")
        table.thead(".table-dark")[
            htpy.tr[
                htpy.th["ID"],
                htpy.th["Type"],
                htpy.th["Status"],
                htpy.th["When"],
                htpy.th["Took"],
                htpy.th["Project"],
                htpy.th["Version"],
                htpy.th["Revision"],
                htpy.th["Error"],
            ]
        ]
        tbody = htm.Block(htpy.tbody)
        for task in recent_tasks:
            error_text = task.error[:50] + "..." if (task.error and (len(task.error) > 50)) else (task.error or "")
            status_class = {
                sql.TaskStatus.QUEUED: ".table-secondary",
                sql.TaskStatus.ACTIVE: ".table-info",
                sql.TaskStatus.COMPLETED: ".table-success",
                sql.TaskStatus.FAILED: ".table-danger",
                sql.TaskStatus.BROKEN: ".table-warning",
            }.get(task.status, "")
            if (task.started is not None) and (task.completed is not None):
                took_seconds = (task.completed - task.started).total_seconds()
                took_text = f"{took_seconds:.1f}s"
            else:
                took_text = ""
            when = task.started or task.scheduled or task.added
            tbody.append(
                htpy.tr(class_=status_class.lstrip(".") if status_class else None)[
                    htpy.td[str(task.id)],
                    htpy.td[task.task_type.value],
                    htpy.td[task.status.value],
                    htpy.td[when.strftime("%Y-%m-%d %H:%M:%S")],
                    htpy.td[took_text],
                    htpy.td[task.project_key or ""],
                    htpy.td[task.version_key or ""],
                    htpy.td[task.revision_number or ""],
                    htpy.td[error_text],
                ]
            )
        table.append(tbody.collect())
        page.append(table.collect())

    page.h3["Scheduled tasks"]
    page.p[f"Found {util.plural(len(scheduled_tasks), 'task')}"]

    if scheduled_tasks:
        table = htm.Block(htpy.table, classes=".table.table-sm")
        table.thead(".table-dark")[
            htpy.tr[
                htpy.th["ID"],
                htpy.th["Type"],
                htpy.th["Added"],
                htpy.th["Scheduled"],
                htpy.th["Project"],
                htpy.th["Version"],
                htpy.th["Revision"],
            ]
        ]
        tbody = htm.Block(htpy.tbody)
        for task in scheduled_tasks:
            tbody.append(
                htpy.tr(".table-secondary")[
                    htpy.td[str(task.id)],
                    htpy.td[task.task_type.value],
                    htpy.td[task.added.strftime("%Y-%m-%d %H:%M:%S") if task.added else ""],
                    htpy.td[task.scheduled.strftime("%Y-%m-%d %H:%M:%S") if task.scheduled else ""],
                    htpy.td[task.project_key or ""],
                    htpy.td[task.version_key or ""],
                    htpy.td[task.revision_number or ""],
                ]
            )
        table.append(tbody.collect())
        page.append(table.collect())

    return page.collect()


async def _system_test_message(session: web.Committer) -> web.WerkzeugResponse:
    timestamp = util.format_datetime(datetime.datetime.now(datetime.UTC))
    message = mail.Message(
        email_sender=f"{session.asf_uid}@apache.org",
        email_to="dev@tooling.apache.org",
        subject="Test message",
        body=f"Test sent by {session.asf_uid} at {timestamp}.",
    )
    async with storage.write(session) as write:
        wafc = write.as_foundation_committer()
        mid, send_errors = await wafc.mail.send(message, mail.MailFooterCategory.NONE)
    if send_errors:
        await quart.flash(f"Sending failed: {'; '.join(send_errors)}", "error")
    elif config.is_dev_environment():
        await quart.flash("Dev environment, so the message was logged to sent-email-dev.log and not sent.", "success")
    else:
        await quart.flash(f"Sent test message {mid} to dev@tooling.apache.org.", "success")
    return await session.redirect(system_get, tab="test-message")


async def _system_test_message_tab(session: web.Committer) -> htm.Element:
    rendered_form = await form.render(
        model_cls=SendTestMessageForm,
        action=util.as_url(system_post, tab="test-message"),
        submit_label="Send test message",
        empty=True,
    )
    page = htm.Block()
    page.h2["Send a test message"]
    page.p[
        "Send a test email to ",
        htpy.code["dev@tooling.apache.org"],
        " from ",
        htpy.code[f"{session.asf_uid}@apache.org"],
        " to check that outbound mail works.",
    ]
    page.append(rendered_form)
    return page.collect()


async def _update_keys(asf_uid: str) -> int:
    async def _log_process(process: asyncio.subprocess.Process) -> None:
        try:
            stdout, stderr = await process.communicate()
            if process.returncode != 0:
                log.error(f"keys_import.py exited with code {process.returncode}")
            else:
                log.info(f"keys_import.py exited with code {process.returncode}")
            if stdout:
                log.info(f"keys_import.py stdout:\n{stdout.decode('utf-8')[:1000]}")
            if stderr:
                log.error(f"keys_import.py stderr:\n{stderr.decode('utf-8')[:1000]}")
        except Exception:
            log.exception("Error reading from subprocess for keys_import.py")

    app = asfquart.APP
    if not hasattr(app, "background_tasks"):
        app.background_tasks = set()

    project_root = config.get().PROJECT_ROOT
    script_path = os.path.join(project_root, "scripts", "keys_import.py")
    env = os.environ.copy()
    python_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{project_root}:{python_path}" if python_path else project_root

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        script_path,
        asf_uid,
        "--apply",
        "--allow-refresh",
        "--allow-undelete",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )

    task = asyncio.create_task(_log_process(process))
    app.background_tasks.add(task)
    task.add_done_callback(app.background_tasks.discard)

    return process.pid


async def _users_browse_as(session: web.Committer, browse_form: BrowseAsUserForm) -> web.WerkzeugResponse:
    # We specifically need to use this on the production server
    import atr.get.root as root

    new_uid = browse_form.uid

    try:
        committer = principal.Committer(safe.AsfUid(new_uid))
        await asyncio.to_thread(committer.verify)
    except (principal.CommitterError, ValueError) as exc:
        await quart.flash(f"Unable to browse as '{new_uid}': {exc}", "error")
        return await session.redirect(users_get, tab="browse-as")

    admin_id: str = session.asf_uid
    existing_admin = session.session.admin_uid
    if isinstance(existing_admin, str) and existing_admin:
        admin_id = existing_admin

    await util.write_session(
        sql.UserSession(
            uid=committer.uid,
            fullname=committer.fullname or committer.uid,
            email=committer.email,
            is_member=committer.isMember,
            is_chair=committer.isChair,
            # is_root=committer.isRoot,
            member_committees=sorted(set(committer.member_committees)),
            participant_committees=sorted(set(committer.participant_committees)),
            mfa=session.session.mfa,
            admin_uid=admin_id,
            ip_address=quart.request.remote_addr,
        )
    )
    log.auth_event("impersonate", admin_id, as_user=committer.uid)

    await quart.flash(
        f"You are now browsing as '{new_uid}'. To return to your own account, please log out and log back in.",
        "success",
    )
    return await session.redirect(root.index)


async def _users_browse_as_tab() -> htm.Element:
    rendered_form = await form.render(
        model_cls=BrowseAsUserForm,
        action=util.as_url(users_post, tab="browse-as"),
        submit_label="Browse as this user",
    )
    content = await template.render("browse-as.html", form=rendered_form)
    return htm.div[markupsafe.Markup(content)]


async def _users_embargo_denials_tab() -> htm.Element:
    denials, total = await asyncio.to_thread(_embargo_denials, _audit_cutoff(_EMBARGO_DENIAL_DAYS))
    tbody = htm.Block(htm.tbody)
    for denial in denials:
        event = denial["event"]
        tbody.tr[
            htm.td[util.format_datetime(datetime.datetime.fromisoformat(denial["timestamp"]))],
            htm.td[htm.code[event["release_key"]]],
            htm.td[event.get("request_user_id", "Anonymous")],
            htm.td[event.get("admin_user_id", "")],
            htm.td[event.get("source_ip", "")],
            htm.td[event.get("request_id", "")],
        ]
    block = htm.Block()
    block.h2["Embargo denials"]
    block.p[
        f"Requests refused access to an existing embargoed release in the last {_EMBARGO_DENIAL_DAYS} days,"
        " newest first."
    ]
    if not denials:
        block.div(".alert.alert-info")["No embargo denials were recorded in this period."]
        return block.collect()
    if total > len(denials):
        block.p[f"Showing the newest {len(denials)} of {total} denials."]
    labels = ["Time (UTC)", "Release", "User ID", "Admin", "IP address", "Request ID"]
    table = htm.table(".table.table-sm.table-striped.table-bordered.text-nowrap")[
        htm.thead[htm.tr[[htm.th[label] for label in labels]]], tbody.collect()
    ]
    block.append(htm.div(".table-responsive.atr-embargo-denials-scroll")[table])
    return block.collect()


async def _users_ldap_tab(lookup_form: LdapLookupForm | None) -> htm.Element:
    uid_query = None
    email_query = None
    if lookup_form is not None:
        # TODO: This is one case where we should perhaps allow str | None on the form
        uid_query = lookup_form.uid if lookup_form.uid else None
        email_query = lookup_form.email if lookup_form.email else None

    ldap_params: ldap.SearchParameters | None = None
    if uid_query or email_query:
        bind_dn = quart.current_app.config.get("LDAP_BIND_DN")
        bind_password = quart.current_app.config.get("LDAP_BIND_PASSWORD")

        start = time.perf_counter_ns()
        ldap_params = ldap.SearchParameters(
            uid_query=uid_query,
            email_query=email_query,
            bind_dn_from_config=bind_dn,
            bind_password_from_config=bind_password,
        )
        await asyncio.to_thread(ldap.search, ldap_params)
        end = time.perf_counter_ns()
        log.info(f"LDAP search took {(end - start) / 1000000} ms")

    rendered_form = await form.render(
        model_cls=LdapLookupForm,
        action=util.as_url(users_post, tab="ldap"),
        submit_label="Lookup",
        defaults={"uid": uid_query, "email": email_query},
    )
    content = await template.render(
        "ldap-lookup.html",
        form=rendered_form,
        ldap_params=ldap_params,
        ldap_query_performed=ldap_params is not None,
        uid_query=uid_query,
    )
    return htm.div[markupsafe.Markup(content)]


async def _users_notify_pat_owners(session: web.Committer, notice_form: NotifyPATOwnersForm) -> web.WerkzeugResponse:
    async with storage.write(session) as write:
        count = await write.as_foundation_admin().tokens.notify_revoked_pat_owners(
            notice_form.revocation_id, notice_form.subject, notice_form.body
        )
    if count is None:
        await quart.flash("This notice was already queued or is no longer available.", "info")
    else:
        await web.flash_success(
            htm.p[f"Queued the notice for {util.plural(count, 'affected user')}."],
            htm.a(href=util.as_url(system_get, tab="tasks"))["View delivery status"],
        )
    return await session.redirect(users_get, tab="revoke-all-tokens")


async def _users_page(
    session: web.Committer, active_tab: str, query_args: SessionsQuery, ldap_form: LdapLookupForm | None = None
) -> str:
    tab_items = [
        htm.Tab("browse-as", "Browse as user", _users_browse_as_tab),
        htm.Tab("ldap", "LDAP lookup", lambda: _users_ldap_tab(ldap_form)),
        htm.Tab("sessions", "Sessions", lambda: _users_sessions_tab(query_args)),
        htm.Tab("revoke-tokens", "Revoke tokens", _users_revoke_tokens_tab),
        htm.Tab(
            "revoke-all-tokens",
            "Revoke all user PATs",
            lambda: _users_revoke_all_tokens_tab(session, query_args.revocation_id),
        ),
        htm.Tab("revoke-ssh-keys", "Revoke SSH keys", _users_revoke_ssh_keys_tab),
        htm.Tab(
            "system-tokens",
            "System tokens",
            lambda: _users_system_tokens_tab(session, query_args.edit, query_args.revoke, query_args.rotate),
        ),
        htm.Tab("rotate-jwt", "Rotate JWT key", _users_rotate_jwt_tab),
        htm.Tab("embargo-denials", "Embargo denials", _users_embargo_denials_tab),
    ]
    page = htm.Block()
    page.h1["Users"]
    page.append(await htm.tabs(tab_items, active_key=active_tab, base_url=util.as_url(users_get)))
    return await template.render("admin-blank.html", title="Users", content=page.collect())


async def _users_revocation_notice_tab(session: web.Committer, revocation_id: str) -> htm.Element:
    async with storage.write(session) as write:
        revocation = await write.as_foundation_admin().tokens.pat_revocation(revocation_id)
    if revocation is None:
        await quart.flash("This notice was already queued or is no longer available.", "info")
        return await _users_revoke_all_tokens_tab(session)
    page = htm.Block()
    page.h2["Notify affected users"]
    page.p[f"{util.plural(revocation.count, 'user PAT')} revoked at {util.format_datetime(revocation.revoked)}."]
    page.p[
        "Please choose whether to email all affected users (using the form below), or ",
        htm.a(href=util.as_url(system_get, tab="banner"))["change the site banner"],
        " or do nothing.",
    ]
    page.p[
        "To: ",
        htm.code[f"{session.asf_uid}@apache.org"],
        f". BCC: {util.plural(len([uid for uid in revocation.owners if uid != session.asf_uid]), 'affected user')}.",
    ]
    page.append(
        await form.render(
            model_cls=NotifyPATOwnersForm,
            action=util.as_url(users_post, tab="revoke-all-tokens", revocation_id=revocation_id),
            defaults={"revocation_id": revocation_id},
            submit_label=f"Email {util.plural(len(revocation.owners), 'affected user')}",
            confirm="Send this notice to the affected users?",
        )
    )
    return page.collect()


async def _users_revoke_all_tokens(session: web.Committer) -> web.WerkzeugResponse:
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        revocation = await wafa.tokens.revoke_all_users_tokens()
        project_jwts = await wafa.tokens.revoke_all_project_jwts()
    if project_jwts > 0:
        await quart.flash(f"Revoked {util.plural(project_jwts, 'workflow project JWT')}.", "success")
    if revocation is None:
        await quart.flash("No user PATs found.", "info")
        return await session.redirect(users_get, tab="revoke-all-tokens")
    await quart.flash(
        f"Revoked {util.plural(revocation.count, 'user PAT')} "
        f"belonging to {util.plural(len(revocation.owners), 'user')}.",
        "success",
    )
    return await session.redirect(users_get, tab="revoke-all-tokens", revocation_id=revocation.id)


async def _users_revoke_all_tokens_tab(session: web.Committer, revocation_id: str | None = None) -> htm.Element:
    if revocation_id:
        return await _users_revocation_notice_tab(session, revocation_id)
    rendered_form = await form.render(
        model_cls=RevokeAllTokensForm,
        action=util.as_url(users_post, tab="revoke-all-tokens"),
        submit_label="Revoke all user PATs",
        submit_classes="btn-danger",
    )
    block = htm.Block()
    block.h2["Revoke all user PATs"]
    block.append(
        htm.div(".alert.alert-danger", role="alert")[
            "This deletes the Personal Access Tokens of every user at once. Any JWT issued from them stops"
            " working immediately, and affected users must create new PATs. System tokens, browser sessions and SSH"
            " keys are not affected."
        ]
    )
    block.append(rendered_form)
    return block.collect()


async def _users_revoke_ssh_keys(session: web.Committer, revoke_form: RevokeUserSSHKeysForm) -> web.WerkzeugResponse:
    target_uid = revoke_form.asf_uid

    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        persistent_count, workflow_count = await wafa.ssh.revoke_all_user_keys(target_uid)

    total = persistent_count + workflow_count
    if total > 0:
        parts = []
        if persistent_count > 0:
            parts.append(util.plural(persistent_count, "persistent key"))
        if workflow_count > 0:
            parts.append(util.plural(workflow_count, "workflow key"))
        await quart.flash(f"Revoked {' and '.join(parts)} for {target_uid}.", "success")
    else:
        await quart.flash(f"No SSH keys found for {target_uid}.", "info")

    return await session.redirect(users_get, tab="revoke-ssh-keys")


async def _users_revoke_ssh_keys_tab() -> htm.Element:
    via = sql.validate_instrumented_attribute
    ssh_key_counts: list[tuple[str, int]] = []
    workflow_key_counts: list[tuple[str, int]] = []
    async with db.session() as data:
        ssh_stmt = (
            sqlmodel.select(
                sql.SSHKey.asf_uid,
                sqlmodel.func.count(),
            )
            .group_by(sql.SSHKey.asf_uid)
            .order_by(sql.SSHKey.asf_uid)
        )
        ssh_rows = await data.execute_query(ssh_stmt)
        ssh_key_counts = [(row[0], row[1]) for row in ssh_rows]

        workflow_stmt = (
            sqlmodel.select(
                sql.WorkflowSSHKey.asf_uid,
                sqlmodel.func.count(),
            )
            .where(
                via(sql.WorkflowSSHKey.revoked).is_(False),
                sql.WorkflowSSHKey.expires > int(time.time()),
            )
            .group_by(sql.WorkflowSSHKey.asf_uid)
            .order_by(sql.WorkflowSSHKey.asf_uid)
        )
        workflow_rows = await data.execute_query(workflow_stmt)
        workflow_key_counts = [(row[0], row[1]) for row in workflow_rows]

    rendered_form = await form.render(
        model_cls=RevokeUserSSHKeysForm,
        action=util.as_url(users_post, tab="revoke-ssh-keys"),
        submit_label="Revoke all SSH keys",
    )
    content = await template.render(
        "revoke-user-ssh-keys.html",
        form=rendered_form,
        ssh_key_counts=ssh_key_counts,
        workflow_key_counts=workflow_key_counts,
    )
    return htm.div[markupsafe.Markup(content)]


async def _users_revoke_tokens(session: web.Committer, revoke_form: RevokeUserTokensForm) -> web.WerkzeugResponse:
    # audit_guidance PAT revocation does not terminate web sessions
    # audit_guidance PATs and OAuth sessions are independent auth paths
    target_uid = revoke_form.asf_uid

    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        count = await wafa.tokens.revoke_all_user_tokens(target_uid)

    if count > 0:
        await quart.flash(f"Revoked {util.plural(count, 'token')} for {target_uid}.", "success")
    else:
        await quart.flash(f"No tokens found for {target_uid}.", "info")

    return await session.redirect(users_get, tab="revoke-tokens")


async def _users_revoke_tokens_tab() -> htm.Element:
    # (uid, owned_count, minted_count). owned counts user PATs the uid holds;
    # minted counts system PATs the uid created. Both are revoked by the form
    # below, so they need to appear in the same view.
    token_counts: list[tuple[str, int, int]] = []
    async with db.session() as data:
        via = sql.validate_instrumented_attribute
        owned_stmt = (
            sqlmodel.select(sql.PersonalAccessToken.asfuid, sqlmodel.func.count())
            .where(via(sql.PersonalAccessToken.asfuid).is_not(None))
            .group_by(sql.PersonalAccessToken.asfuid)
        )
        minted_stmt = (
            sqlmodel.select(sql.PersonalAccessToken.created_by, sqlmodel.func.count())
            .where(via(sql.PersonalAccessToken.is_system).is_(True))
            .group_by(sql.PersonalAccessToken.created_by)
        )
        owned_rows = await data.execute_query(owned_stmt)
        minted_rows = await data.execute_query(minted_stmt)

        owned = {row[0]: row[1] for row in owned_rows}
        minted = {row[0]: row[1] for row in minted_rows}
        token_counts = sorted(
            ((uid, owned.get(uid, 0), minted.get(uid, 0)) for uid in (owned.keys() | minted.keys())),
            key=lambda row: row[0],
        )

    rendered_form = await form.render(
        model_cls=RevokeUserTokensForm,
        action=util.as_url(users_post, tab="revoke-tokens"),
        submit_label="Revoke all tokens",
        submit_classes="btn-danger",
    )
    content = await template.render("revoke-user-tokens.html", form=rendered_form, token_counts=token_counts)
    return htm.div[markupsafe.Markup(content)]


async def _users_rotate_jwt(session: web.Committer) -> web.WerkzeugResponse:
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.tokens.rotate_jwt_signing_key()
    await quart.flash("Rotated the JWT signing key. All existing JWTs are now invalid.", "success")
    return await session.redirect(users_get, tab="rotate-jwt")


async def _users_rotate_jwt_tab() -> htm.Element:
    rendered_form = await form.render(
        model_cls=RotateJwtKeyForm,
        action=util.as_url(users_post, tab="rotate-jwt"),
        submit_label="Rotate JWT key",
        submit_classes="btn-danger",
    )
    block = htm.Block()
    block.h2["Rotate JWT key"]
    block.p["Rotate the JWT signing key immediately. This will invalidate all currently usable JWTs."]
    block.append(rendered_form)
    return block.collect()


def _users_sessions_page_url(limit: int, offset: int | None) -> str | None:
    if offset is None:
        return None
    return util.as_url(users_get, tab="sessions", limit=limit, offset=offset)


async def _users_sessions_tab(query_args: SessionsQuery) -> htm.Element:
    sessions = await asfquart.APP.sessions.current()
    page_sessions = sessions[query_args.offset : (query_args.offset + query_args.limit)]
    pagination = web.page_nav(query_args.offset, query_args.limit, len(sessions), len(page_sessions))
    paged = (pagination.previous_offset is not None) or (pagination.next_offset is not None)
    tbody = htm.Block(htm.tbody)
    for user_session in page_sessions:
        tbody.tr[
            htm.td[htm.code[user_session.uid]],
            htm.td[htm.code[user_session.admin_uid] if user_session.admin_uid else ""],
            htm.td[util.format_datetime(int(user_session.cts))],
            htm.td[util.format_datetime(int(user_session.uts))],
            htm.td[user_session.ip_address or "unknown"],
        ]
    block = htm.Block()
    block.h2["Sessions"]
    block.p["Every recorded session, most recently active first."]
    if paged and page_sessions:
        block.p[f"Showing sessions {pagination.start} to {pagination.end} of {len(sessions)}."]
    if sessions and (not page_sessions):
        block.div(".alert.alert-info")[f"No sessions to show on this page ({len(sessions)} total)."]
    else:
        block.append(
            htm.table(".table.table-sm.table-striped.table-bordered")[
                htm.thead[
                    htm.tr[
                        htm.th["User ID"],
                        htm.th["Admin"],
                        htm.th["Created"],
                        htm.th["Last active"],
                        htm.th["IP address"],
                    ]
                ],
                tbody.collect(),
            ]
        )
    if paged:
        render.html_page_nav(
            block,
            aria_label="Session pages",
            previous_url=_users_sessions_page_url(query_args.limit, pagination.previous_offset),
            next_url=_users_sessions_page_url(query_args.limit, pagination.next_offset),
        )
    return block.collect()


async def _users_system_token(
    session: web.Committer,
    token_form: CreateSystemTokenForm | EditSystemTokenForm | RevokeSystemTokenForm | RotateSystemTokenForm,
) -> web.WerkzeugResponse:
    match token_form:
        case CreateSystemTokenForm():
            return await _users_system_token_create(session, token_form)
        case EditSystemTokenForm():
            return await _users_system_token_edit(session, token_form)
        case RevokeSystemTokenForm():
            return await _users_system_token_revoke(session, token_form)
        case RotateSystemTokenForm():
            return await _users_system_token_rotate(session, token_form)


async def _users_system_token_create(
    session: web.Committer, create_form: CreateSystemTokenForm
) -> web.WerkzeugResponse:
    secret = _SystemTokenSecret.create()
    allowed_ip = create_form.allowed_ip.strip() or None

    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        await wafa.tokens.add_system_token(
            secret.token_hash, secret.created, secret.expires, create_form.label, allowed_ip
        )

    await secret.flash("New system token", create_form.label)
    return await session.redirect(users_get, tab="system-tokens")


async def _users_system_token_edit(session: web.Committer, edit_form: EditSystemTokenForm) -> web.WerkzeugResponse:
    allowed_ip = edit_form.allowed_ip or None
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        updated = await wafa.tokens.set_system_token_allowed_ip(edit_form.token_id, allowed_ip)

    if updated:
        await quart.flash("System token IP restrictions updated.", "success")
    else:
        await quart.flash("System token not found.", "info")
    return await session.redirect(users_get, tab="system-tokens")


async def _users_system_token_revoke(
    session: web.Committer, revoke_form: RevokeSystemTokenForm
) -> web.WerkzeugResponse:
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        revoked = await wafa.tokens.revoke_system_token(revoke_form.token_id)

    if revoked:
        await quart.flash("System token revoked.", "success")
    else:
        await quart.flash("System token not found.", "info")
    return await session.redirect(users_get, tab="system-tokens")


async def _users_system_token_rotate(
    session: web.Committer, rotate_form: RotateSystemTokenForm
) -> web.WerkzeugResponse:
    secret = _SystemTokenSecret.create()
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        rotated = await wafa.tokens.rotate_system_token(
            rotate_form.token_id, secret.token_hash, secret.created, secret.expires
        )

    if rotated is None:
        await quart.flash("System token not found.", "info")
    else:
        await secret.flash("Rotated system token", rotated.label or str(rotated.id))
    return await session.redirect(users_get, tab="system-tokens")


async def _users_system_tokens_tab(
    session: web.Committer, edit: str | None, revoke: str | None, rotate: str | None
) -> htm.Element:
    async with storage.write(session) as write:
        wafa = write.as_foundation_admin()
        tokens = await wafa.tokens.list_system_tokens()

    edit_form = None
    edit_token = None
    revoke_form = None
    revoke_token = None
    rotate_form = None
    rotate_token = None
    rows = []
    for token in tokens:
        if str(token.id) == edit:
            edit_token = token
            edit_form = await form.render(
                model_cls=EditSystemTokenForm,
                action=util.as_url(users_post, tab="system-tokens", edit=token.id),
                submit_label="Save IP restrictions",
                submit_classes="btn-danger",
                cancel_url=util.as_url(users_get, tab="system-tokens"),
                defaults={"token_id": token.id, "allowed_ip": token.allowed_ip or ""},
            )
        if str(token.id) == revoke:
            revoke_token = token
            revoke_form = await form.render(
                model_cls=RevokeSystemTokenForm,
                action=util.as_url(users_post, tab="system-tokens", revoke=token.id),
                submit_label="Revoke system token",
                submit_classes="btn-danger",
                cancel_url=util.as_url(users_get, tab="system-tokens"),
                defaults={"token_id": token.id},
            )
        if str(token.id) == rotate:
            rotate_token = token
            rotate_form = await form.render(
                model_cls=RotateSystemTokenForm,
                action=util.as_url(users_post, tab="system-tokens", rotate=token.id),
                submit_label="Rotate system token",
                submit_classes="btn-danger",
                cancel_url=util.as_url(users_get, tab="system-tokens"),
                defaults={"token_id": token.id},
            )
        edit_url = util.as_url(users_get, tab="system-tokens", edit=token.id)
        revoke_url = util.as_url(users_get, tab="system-tokens", revoke=token.id)
        rotate_url = util.as_url(users_get, tab="system-tokens", rotate=token.id)
        rows.append((token, edit_url, revoke_url, rotate_url))
    action = util.as_url(users_post, tab="system-tokens")
    create_form = await form.render(model_cls=CreateSystemTokenForm, action=action, submit_label="Create system token")
    content = await template.render(
        "system-tokens.html",
        create_form=create_form,
        edit_form=edit_form,
        edit_token=edit_token,
        revoke_form=revoke_form,
        revoke_token=revoke_token,
        rotate_form=rotate_form,
        rotate_token=rotate_token,
        rows=rows,
        format_datetime=util.format_datetime,
    )
    return htm.div[markupsafe.Markup(content)]


def _validate_allowed_ips(value: str) -> str:
    # Entries keep the spelling the admin typed, so 1.2.3.4 stays as is rather
    # than becoming 1.2.3.4/32, but whitespace and empty entries are tidied away
    parts = [part.strip() for part in value.split(",")]
    parts = [part for part in parts if part]
    if not parts:
        return ""
    try:
        sql.PersonalAccessToken.parse_allowed_ips(value)
    except ValueError as e:
        raise ValueError("Allowed IPs must be valid IP addresses or CIDRs, separated by commas") from e
    return ", ".join(parts)


async def _validate_jwt_page(rendered_form: htm.Element, result: dict[str, Any] | None) -> str:
    page = htm.Block()
    page.h1["Validate JWT"]
    page.p["Paste a JWT below to inspect unverified details and full verification results."]

    page.append(rendered_form)

    if result is not None:
        page.h2["Result"]
        result_text = json.dumps(result, indent=2, sort_keys=True, default=str)
        page.pre[htm.code[result_text]]

    return await template.blank(
        title="Validate JWT",
        content=page.collect(),
    )
