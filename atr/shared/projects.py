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

import enum
import re
from typing import Annotated, Final, Literal

import pydantic

import atr.config as config
import atr.constants as constants
import atr.construct as construct
import atr.form as form
import atr.models.calver as calver
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.validation as validation
import atr.shared.distribution as distribution
import atr.upload_restrictions as upload_restrictions
import atr.util as util

type COMPOSE = Literal["compose"]
type EDIT_CYCLE_DATES = Literal["edit_cycle_dates"]
type EDIT_METADATA = Literal["edit_metadata"]
type EDIT_VERSION_SCHEME = Literal["edit_version_scheme"]
type FINISH = Literal["finish"]
type SECURITY = Literal["security"]
type VOTE = Literal["vote"]
type ADD_CATEGORY = Literal["add_category"]
type ADD_EXPECTED_DISTRIBUTIONS = Literal["add_expected_distributions"]
type ADD_EXPECTED_PURLS = Literal["add_expected_purls"]
type REMOVE_EXPECTED_DISTRIBUTION = Literal["remove_expected_distribution"]
type SEED_EXPECTED_DISTRIBUTIONS = Literal["seed_expected_distributions"]
type REMOVE_CATEGORY = Literal["remove_category"]
type ADD_LANGUAGE = Literal["add_language"]
type REMOVE_LANGUAGE = Literal["remove_language"]
type CLEAR_CYCLE_OVERRIDE = Literal["clear_cycle_override"]
type MOVE_CYCLE_OVERRIDES = Literal["move_cycle_overrides"]
type REMOVE_CYCLE_OVERRIDES = Literal["remove_cycle_overrides"]

_EXPECTED_VERSION_HELP: Final = (
    "Leave empty when the package version is the release version. May use {{MAJOR_VERSION}},"
    " {{PROJECT_KEY}}, and {{VERSION}}, for example {{VERSION}}-jdk17."
)


def validate_display_name(val: str) -> str:
    """Apply the Apache project display name rules. Returns the normalised value.

    The form's "Apache" prefix is added automatically, so callers may submit
    either "Example Components" or "Apache Example Components" — both yield
    "Apache Example Components". The leading "Apache" is stripped
    case-insensitively, so "apache example" and "APACHE Example" also work.
    Raises ValueError on failure. Shared between AddProjectForm and
    EditMetadataForm so the two stay in lockstep.
    """
    display_name = val.strip()
    # Normalise spaces in the display name
    display_name = re.sub(r"  +", " ", display_name)

    if not display_name:
        raise ValueError("Name is required.")

    # Strip a leading "Apache" (any case) so users who type the prefix out of
    # habit aren't punished. The canonical "Apache " is reapplied below.
    leading_apache = re.match(r"^[Aa][Pp][Aa][Cc][Hh][Ee](?:\s+|$)", display_name)
    if leading_apache:
        display_name = display_name[leading_apache.end() :]

    if not display_name:
        raise ValueError("Name must have at least two words.")

    display_name = f"Apache {display_name}"

    display_name_words = display_name.split(" ")

    # Validate display name uses correct case. Each non-Apache word must either
    # be on the irregular-word allow-list or match one of the structural regexes.
    # This check is sufficient: every regex restricts to alphanumerics, so any
    # string that passes here is already character-safe by construction.
    allowed_irregular_words = {
        ".NET",
        "(APR)",
        "C++",
        "Empire-db",
        "Lucene.NET",
        "Lucene.Net",
        "Lucene.net",
        "for",
        "jclouds",
        "log4net",
    }
    r_pascal_case = re.compile(r"^([A-Z][0-9a-z]*)+$")
    r_camel_case = re.compile(r"^[a-z]*([A-Z][0-9a-z]*)+$")
    r_mod_case = re.compile(r"^mod(_[0-9a-z]+)+$")
    for display_name_word in display_name_words[1:]:
        if display_name_word in allowed_irregular_words:
            continue
        is_pascal_case = r_pascal_case.match(display_name_word)
        is_camel_case = r_camel_case.match(display_name_word)
        is_mod_case = r_mod_case.match(display_name_word)
        if not (is_pascal_case or is_camel_case or is_mod_case):
            raise ValueError(f"Name word {display_name_word!r} must be in PascalCase, camelCase, or mod_ case.")

    return display_name


def _strip_whitespace(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


def _stripped_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _validate_template_variables(value: str, names: frozenset[str]) -> str:
    return construct.validate_template_variables(value, names)


class AddProjectForm(form.Form):
    committee_key: safe.CommitteeKey = form.label("Committee key", widget=form.Widget.HIDDEN)
    committee_key_display: str = form.label(description="Committee key", widget=form.Widget.STATIC, default="")
    display_name: str = form.label(
        "Project name",
        'For example, "Example" or "Example Components". Use title case; the "Apache" prefix is added for you.',
        prefix="Apache",
        required=True,
    )
    key: Annotated[safe.ProjectKey, pydantic.BeforeValidator(_strip_whitespace)] = form.label(
        "Project key",
        'For example, "example" or "example-components". '
        "You must start with your committee key (above), and you must use lower case.",
        required=True,
    )

    @pydantic.field_validator("display_name", mode="before")
    @classmethod
    def validate_display_name(cls, val: str) -> str:
        return validate_display_name(val)

    @pydantic.field_validator("key", mode="after")
    @classmethod
    def validate_fields(cls, val: safe.ProjectKey, info: pydantic.ValidationInfo) -> safe.ProjectKey:
        committee_key = str(info.data.get("committee_key"))
        key = str(val)

        if not (key.startswith(committee_key + "-") or (key == committee_key)):
            raise ValueError(f"Key must be '{committee_key}' or start with '{committee_key}-'.")

        return val


class ComposePolicyForm(form.Form):
    variant: COMPOSE = form.value(COMPOSE)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    # Empty for the settings of every cycle, or the cycle these settings are for
    cycle: str = form.label("Cycle", widget=form.Widget.HIDDEN, default="")
    license_check_mode: form.Enum[sql.LicenseCheckMode] = form.label(
        "Source artifact license checker",
        "RAT (the default) and Lightweight scan source artifacts for license headers. Pre-checked skips that scan,"
        " for projects that check headers before uploading. LICENSE and NOTICE are always checked, and so is"
        " DISCLAIMER for podlings. Binary artifacts always get the lightweight checks.",
        widget=form.Widget.RADIO,
    )
    source_excludes_lightweight: str = form.label(
        "Lightweight source excludes",
        "Patterns using .gitignore syntax for files to exclude"
        " from lightweight license header checks on source artifacts."
        " Prefix with /archive-pattern/ to scope a pattern to one archive (globs allowed).",
        widget=form.Widget.TEXTAREA,
        rows=3,
    )
    source_excludes_rat: str = form.label(
        "RAT source excludes",
        "RAT exclude file contents for source artifacts. Used only when no .rat-excludes file exists in the archive.",
        widget=form.Widget.TEXTAREA,
        rows=3,
    )
    rat_excludes_url: str = form.label(
        "RAT excludes URL",
        "URL of a .rat-excludes file we fetch fresh on each checked revision. Must be an"
        " apache.org host or raw.githubusercontent.com.",
        default="",
    )

    @pydantic.field_validator("rat_excludes_url", mode="before")
    @classmethod
    def validate_rat_excludes_url(cls, val: str) -> str:
        validation.validate_fetch_url(val)
        return val


class VotePolicyForm(form.Form):
    variant: VOTE = form.value(VOTE)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    # Empty for the settings of every cycle, or the cycle these settings are for
    cycle: str = form.label("Cycle", widget=form.Widget.HIDDEN, default="")
    email_to: str = form.label(
        "Default vote recipient",
        "The mailing list vote emails default to. Release managers can still override this when starting a vote.",
        widget=form.Widget.CUSTOM,
        default="",
    )
    email_cc: form.StrList = form.label("Default CC")
    email_bcc: form.StrList = form.label("Default BCC")
    result_cc: form.StrList = form.label(
        "Default result recipients",
        "Selected recipients receive the vote result in addition to the vote recipients."
        " Release managers can still change these when resolving a vote.",
        widget=form.Widget.CUSTOM,
    )
    result_bcc: form.StrList = form.label("Default result BCC")
    min_hours: form.Int = form.label(
        "Minimum voting period",
        "The minimum time to run the vote, in hours. Must be between 72 and 168 inclusive.",
        default=72,
    )
    release_checklist: str = form.label(
        "Release checklist",
        widget=form.Widget.CUSTOM,
    )
    vote_comment_template: str = form.label(
        "Vote comment template",
        "Plain text template for vote comments. Voters can edit before submitting.",
        widget=form.Widget.TEXTAREA,
        rows=6,
    )
    vote_comment_template_url: str = form.label(
        "Vote comment template URL",
        "We fetch the"
        " template from this URL whenever the email form is shown, and you can still edit it before sending."
        " Must be an apache.org host or raw.githubusercontent.com.",
        default="",
    )
    start_vote_subject: str = form.label(
        "Start vote subject",
        widget=form.Widget.CUSTOM,
    )
    start_vote_template: str = form.label(
        "Start vote template",
        widget=form.Widget.CUSTOM,
    )
    start_vote_template_url: str = form.label(
        "Start vote template URL",
        "We fetch the"
        " template from this URL whenever the email form is shown, and you can still edit it before sending."
        " Must be an apache.org host or raw.githubusercontent.com.",
        default="",
    )
    finish_vote_subject: str = form.label(
        "Finish vote subject",
        widget=form.Widget.CUSTOM,
    )
    finish_vote_template: str = form.label(
        "Finish vote template",
        widget=form.Widget.CUSTOM,
    )
    finish_vote_template_url: str = form.label(
        "Finish vote template URL",
        "We fetch the"
        " template from this URL whenever the email form is shown, and you can still edit it before sending."
        " Must be an apache.org host or raw.githubusercontent.com.",
        default="",
    )

    @pydantic.field_validator(
        "vote_comment_template_url", "start_vote_template_url", "finish_vote_template_url", mode="before"
    )
    @classmethod
    def validate_template_urls(cls, val: str) -> str:
        validation.validate_fetch_url(val)
        return val

    @pydantic.field_validator("finish_vote_subject")
    @classmethod
    def validate_finish_vote_subject(cls, val: str) -> str:
        validation.validate_email_subject(val)
        return _validate_template_variables(val, construct.FINISH_VOTE_SUBJECT_VARIABLE_NAMES)

    @pydantic.field_validator("finish_vote_template")
    @classmethod
    def validate_finish_vote_template(cls, val: str) -> str:
        return _validate_template_variables(val, construct.FINISH_VOTE_VARIABLE_NAMES)

    @pydantic.field_validator("release_checklist")
    @classmethod
    def validate_release_checklist(cls, val: str) -> str:
        return _validate_template_variables(val, construct.CHECKLIST_VARIABLE_NAMES)

    @pydantic.field_validator("start_vote_subject")
    @classmethod
    def validate_start_vote_subject(cls, val: str) -> str:
        return _validate_template_variables(val, construct.VOTE_SUBJECT_VARIABLE_NAMES)

    @pydantic.field_validator("start_vote_template")
    @classmethod
    def validate_start_vote_template(cls, val: str) -> str:
        return _validate_template_variables(val, construct.VOTE_VARIABLE_NAMES)

    @pydantic.model_validator(mode="after")
    def validate_vote_fields(self) -> VotePolicyForm:
        validation.validate_policy_min_hours(self.min_hours)
        if (self.min_hours == 0) and config.is_production_mode():
            raise ValueError("Minimum voting period must be between 72 and 168 hours inclusive.")
        util.validate_no_duplicate_recipients([*self.result_cc, *self.result_bcc])
        return self


class SecurityForm(form.Form):
    variant: SECURITY = form.value(SECURITY)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    security_contact: str = form.label(
        "Security contact",
        "Where security vulnerability reports for this project should be sent.",
        widget=form.Widget.CUSTOM,
        default="",
    )
    threat_model_link: form.OptionalURL = form.label(
        "Threat model",
        "URL of the project's published, human-readable threat model.",
    )
    threat_model_src_link: form.OptionalURL = form.label(
        "Threat model source",
        "URL of the threat model's plain-text source document.",
    )


class EditCycleDatesForm(form.Form):
    variant: EDIT_CYCLE_DATES = form.value(EDIT_CYCLE_DATES)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    cycle_key: str = form.label("Cycle key", widget=form.Widget.HIDDEN)
    eod: form.OptionalDate = form.label(
        "End of development",
        "When active development on this cycle is planned to stop.",
    )
    eos: form.OptionalDate = form.label(
        "End of support",
        "When this cycle is planned to stop receiving support.",
    )
    eol: form.OptionalDate = form.label(
        "End of life",
        "When this cycle is planned to be retired entirely.",
    )
    lts: form.Bool = form.label(
        "Long-term support",
        "Mark this cycle as a long-term support line.",
    )


class EditMetadataForm(form.Form):
    variant: EDIT_METADATA = form.value(EDIT_METADATA)
    project_key: safe.ProjectKey = form.label("Project key", widget=form.Widget.HIDDEN)
    display_name: str = form.label(
        "Project name",
        'For example, "Example" or "Example Components". Use title case; the "Apache" prefix is added for you.',
        prefix="Apache",
        required=True,
    )
    description: str = form.label(description="Project description", widget=form.Widget.TEXTAREA, required=True)
    short_description: str = form.label(description="Short description", widget=form.Widget.TEXT, default="")
    homepage: form.OptionalURL = form.label(
        "Homepage",
        "Project website URL.",
        required=True,
    )
    lifecycle_page: form.OptionalURL = form.label(
        "Lifecycle page",
        "URL of the page describing this project's release support and lifecycle plans.",
    )
    download_page: str = form.label(
        "Download page",
        "URL of the project's official download page. It can include {{VERSION}}, {{MAJOR_VERSION}} and {{CYCLE}},"
        " which take each release's own values.",
        required=True,
    )
    bug_database: form.OptionalURL = form.label(
        "Bug database",
        "URL of the project's issue tracker (Bugzilla, JIRA, GitHub Issues, etc).",
    )
    mailing_lists: form.OptionalURL = form.label(
        "Mailing lists page",
        "URL of the page on the project website that lists its mailing lists.",
    )
    repositories: form.RepositoryURIList = form.label(
        "Repositories",
        "Repository URLs, one per line.",
        widget=form.Widget.TEXTAREA,
        rows=3,
        required=True,
    )
    standards: form.StandardURIList = form.label(
        "Relevant standards",
        "URLs of standards relevant to the project, one per line.",
        widget=form.Widget.TEXTAREA,
        rows=3,
    )

    @pydantic.field_validator("display_name", mode="before")
    @classmethod
    def validate_display_name(cls, val: str) -> str:
        return validate_display_name(val)

    @pydantic.field_validator("description", mode="after")
    @classmethod
    def validate_description(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A project description is required.")
        return value

    @pydantic.field_validator("download_page", mode="after")
    @classmethod
    def validate_download_page(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A valid URL is required.")
        template = validation.download_page_template(value)
        if error := util.download_page_url_error(template):
            raise ValueError(error)
        return template

    @pydantic.field_validator("homepage", mode="after")
    @classmethod
    def validate_required_urls(cls, value: pydantic.HttpUrl | None) -> pydantic.HttpUrl | None:
        if value is None:
            raise ValueError("A valid URL is required.")
        return value

    @pydantic.field_validator("repositories", mode="after")
    @classmethod
    def validate_repositories(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("At least one repository is required.")
        return value


def edit_metadata_defaults(project: sql.Project) -> dict[str, str]:
    return {
        "project_key": str(project.key),
        "display_name": (project.name or "").removeprefix("Apache "),
        "description": project.description or "",
        "short_description": project.short_description or "",
        "homepage": project.homepage or "",
        "lifecycle_page": project.lifecycle_page or "",
        "download_page": validation.download_page_variables_unescaped(project.download_page or ""),
        "bug_database": project.bug_database or "",
        "mailing_lists": project.mailing_lists or "",
        "repositories": "\n".join(project.repositories),
        "standards": "\n".join(project.standards),
    }


class EditVersionSchemeForm(form.Form):
    variant: EDIT_VERSION_SCHEME = form.value(EDIT_VERSION_SCHEME)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    version_method: form.Enum[sql.VersionMethod] = form.label(
        "Version method",
        "How this project numbers releases. Determines how cycles are derived from versions.",
        widget=form.Widget.RADIO,
    )
    version_pattern: str = form.label(
        "Version pattern",
        "Optional regex that release versions must match. Leave empty to accept any version.",
    )
    cycle_match: str = form.label(
        "Cycle match",
        "For semver projects: a regex applied to the version string; capture group 1 is the cycle name."
        r" For example, (\d+)\..* maps version 2.0.1 into cycle 2."
        " Leave empty for projects that keep a single default cycle.",
    )
    calver_format: str = form.label(
        "Cycle format",
        "For calver projects: a date format describing the version shape."
        " Tokens YYYY/YY, MM/M, DD/D and N (a serial), with literal separators."
        " Wrap the part that names the cycle in parentheses, e.g. (YY.MM).N."
        " Leave empty for projects that keep a single default cycle.",
    )
    branch_template: str = form.label(
        "Branch template",
        "Optional naming hint for source branches per cycle. Not currently enforced.",
    )
    require_version_in_filenames: form.Bool = form.label(
        "Require version in filenames",
        "If enabled, every artifact filename must contain the release version.",
        widget=form.Widget.CHECKBOX,
        default=False,
    )

    @pydantic.field_validator("version_pattern", mode="before")
    @classmethod
    def validate_version_scheme(cls, val: str) -> str:
        version_pattern = val.strip()
        if version_pattern:
            try:
                validation.compile_project_pattern(version_pattern)
            except ValueError as e:
                raise ValueError(f"Version pattern is not a valid regex: {e}")
        return val

    @pydantic.field_validator("cycle_match", mode="before")
    @classmethod
    def validate_cycle_match(cls, val: str) -> str:
        cycle_match = val.strip()
        if cycle_match:
            try:
                compiled = validation.compile_project_pattern(cycle_match, captures=True)
            except ValueError as e:
                raise ValueError(f"Cycle match is not a valid regex: {e}")
            # capture group 1 is the cycle name
            if compiled.groups < 1:
                raise ValueError("Cycle match must contain at least one capture group for the cycle name.")

        return val

    @pydantic.field_validator("calver_format", mode="before")
    @classmethod
    def validate_calver_format(cls, val: str) -> str:
        calver_format = val.strip()
        if calver_format:
            calver.validate(calver_format)
        return val


class FinishPolicyForm(form.Form):
    variant: FINISH = form.value(FINISH)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    # Empty for the settings of every cycle, or the cycle these settings are for
    cycle: str = form.label("Cycle", widget=form.Widget.HIDDEN, default="")
    download_path_suffix: str = form.label(
        "Default publish location",
        "Where each release's files are published, beneath your committee's directory. May use"
        " {{MAJOR_VERSION}}, {{PROJECT_KEY}}, and {{VERSION}}. Leave empty for the default: the"
        " committee's directory itself for a top-level project, {{PROJECT_KEY}}-{{VERSION}} for"
        " any other. Files cannot be moved once published, so match the layout you already use.",
        default="",
    )
    archive_prior_release: form.Bool = form.label(
        "Allow auto-archive",
        "If enabled, allows a new release to auto archive the prior release in the cycle."
        " If you support more than one line at a time, set up cycles under Project, Version scheme first.",
        widget=form.Widget.CHECKBOX,
        default=False,
    )
    announce_release_subject: str = form.label(
        "Announce release subject",
        widget=form.Widget.CUSTOM,
    )
    announce_release_template: str = form.label(
        "Announce release template",
        widget=form.Widget.CUSTOM,
    )
    announce_release_template_url: str = form.label(
        "Announce release template URL",
        "We fetch the"
        " template from this URL whenever the email form is shown, and you can still edit it before sending."
        " Must be an apache.org host or raw.githubusercontent.com.",
        default="",
    )
    email_to: str = form.label(
        "Default announce recipient",
        "The mailing list announcements default to. Release managers can still override this when announcing.",
        widget=form.Widget.CUSTOM,
        default="",
    )
    email_cc: form.StrList = form.label("Default CC")
    email_bcc: form.StrList = form.label("Default BCC")

    @pydantic.field_validator("download_path_suffix", mode="before")
    @classmethod
    def validate_download_path_suffix(cls, val: str) -> str:
        validation.validate_download_path_suffix(val)
        return val

    @pydantic.field_validator("announce_release_template_url", mode="before")
    @classmethod
    def validate_announce_release_template_url(cls, val: str) -> str:
        validation.validate_fetch_url(val)
        return val

    @pydantic.field_validator("announce_release_subject")
    @classmethod
    def validate_announce_release_subject(cls, val: str) -> str:
        return _validate_template_variables(val, construct.ANNOUNCE_SUBJECT_VARIABLE_NAMES)

    @pydantic.field_validator("announce_release_template")
    @classmethod
    def validate_announce_release_template(cls, val: str) -> str:
        return _validate_template_variables(val, construct.ANNOUNCE_VARIABLE_NAMES)


class AddCategoryForm(form.Form):
    variant: ADD_CATEGORY = form.value(ADD_CATEGORY)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    category_to_add: str = form.label("New category name", required=True)


class RemoveCategoryForm(form.Form):
    variant: REMOVE_CATEGORY = form.value(REMOVE_CATEGORY)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    category_to_remove: str = form.label("Category to remove", widget=form.Widget.HIDDEN)


class AddLanguageForm(form.Form):
    variant: ADD_LANGUAGE = form.value(ADD_LANGUAGE)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    language_to_add: str = form.label("New language name", required=True)


class RemoveLanguageForm(form.Form):
    variant: REMOVE_LANGUAGE = form.value(REMOVE_LANGUAGE)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    language_to_remove: str = form.label("Language to remove", widget=form.Widget.HIDDEN)


class AddExpectedDistributionsForm(form.Form):
    variant: ADD_EXPECTED_DISTRIBUTIONS = form.value(ADD_EXPECTED_DISTRIBUTIONS)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    platform: form.Enum[distribution.DistributionPlatform] = form.label("Platform", widget=form.Widget.SELECT)
    owner_namespace: safe.OptionalOwnerNamespace = form.label(
        "Owner or namespace",
        distribution.OWNER_NAMESPACE_HELP,
    )
    packages: str = form.label("Packages", "One per line.", widget=form.Widget.TEXTAREA, required=True)
    version_pattern: str = form.label("Version", _EXPECTED_VERSION_HELP, default="")


class AddExpectedPurlsForm(form.Form):
    variant: ADD_EXPECTED_PURLS = form.value(ADD_EXPECTED_PURLS)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    purls: str = form.label(
        "Package URLs",
        "One per line, each with a version. The version may use {{MAJOR_VERSION}}, {{PROJECT_KEY}},"
        " and {{VERSION}}, for example pkg:maven/org.apache.example/example-core@{{VERSION}}.",
        widget=form.Widget.TEXTAREA,
        required=True,
    )


class RemoveExpectedDistributionForm(form.Form):
    variant: REMOVE_EXPECTED_DISTRIBUTION = form.value(REMOVE_EXPECTED_DISTRIBUTION)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    platform: form.Enum[distribution.DistributionPlatform] = form.label("Platform", widget=form.Widget.HIDDEN)
    owner_namespace: str = form.label("Owner namespace", widget=form.Widget.HIDDEN)
    package: str = form.label("Package", widget=form.Widget.HIDDEN)
    version_pattern: str = form.label("Version", widget=form.Widget.HIDDEN)


class SeedExpectedDistributionsForm(form.Form):
    variant: SEED_EXPECTED_DISTRIBUTIONS = form.value(SEED_EXPECTED_DISTRIBUTIONS)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)


class ClearCycleOverrideForm(form.Form):
    variant: CLEAR_CYCLE_OVERRIDE = form.value(CLEAR_CYCLE_OVERRIDE)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    cycle: str = form.label("Cycle", widget=form.Widget.HIDDEN)
    # A release policy field, with the recipient action when the field is recipient_defaults
    field: str = form.label("Setting", widget=form.Widget.HIDDEN)
    action: str = form.label("Recipient action", widget=form.Widget.HIDDEN, default="")


class MoveCycleOverridesForm(form.Form):
    variant: MOVE_CYCLE_OVERRIDES = form.value(MOVE_CYCLE_OVERRIDES)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    cycle: str = form.label("Cycle", widget=form.Widget.HIDDEN)
    target: str = form.label("Move to")


class RemoveCycleOverridesForm(form.Form):
    variant: REMOVE_CYCLE_OVERRIDES = form.value(REMOVE_CYCLE_OVERRIDES)
    project_key: safe.ProjectKey = form.label("Project name", widget=form.Widget.HIDDEN)
    cycle: str = form.label("Cycle", widget=form.Widget.HIDDEN)


class CompleteApprovalRequest(form.Form):
    approval_request_id: form.Int = form.label("Approval request ID", widget=form.Widget.HIDDEN)


class ConfirmReleaseArchival(form.Form):
    confirm_archive: Literal["ARCHIVE"] = form.label("Confirmation", "Type ARCHIVE to confirm.", required=True)


class RequestApprovalForm(form.Form):
    vote: str = form.label("Vote", widget=form.Widget.STATIC, default="")
    explanation: str = form.label(
        "Explanation",
        "Optional. Shown to the PMC in the CAP vote description.",
        default="",
        widget=form.Widget.TEXTAREA,
        max_length=constants.CAP_EXPLANATION_MAX_LENGTH,
        rows=6,
    )


class KeyserverUploadForm(form.Form):
    enabled: form.Bool = form.label(
        "Upload signing keys to keyserver.ubuntu.com",
        "Maven Central checks signatures with keys from public keyservers. ATR uploads the committee keys that "
        "signed this project's Maven bundles, with their names, email addresses and certifications. A keyserver "
        "can't remove an uploaded key.",
        widget=form.Widget.CHECKBOX,
        default=False,
    )


class UploadRefType(enum.Enum):
    ANY = "Any branch or tag"
    BRANCH = "Branches"
    TAG = "Tags"


# The value ProjectSecurityOptions.github_upload_ref_type holds for each
UPLOAD_REF_TYPES: Final[dict[UploadRefType, str]] = {
    UploadRefType.ANY: "",
    UploadRefType.BRANCH: "branch",
    UploadRefType.TAG: "tag",
}


class UploadRestrictionsForm(form.Form):
    workflow_paths: str = form.label(
        "Workflow paths",
        "One per line, each starting with .github/workflows/. Leave empty for any workflow.",
        default="",
        widget=form.Widget.TEXTAREA,
        rows=3,
    )
    ref_type: form.Enum[UploadRefType] = form.label(
        "Branches or tags",
        "What the workflow has to run on.",
        widget=form.Widget.RADIO,
    )
    ref_patterns: str = form.label(
        "Branch or tag patterns",
        "One per line, such as main, release/* or v*. A * stops at a slash. Leave empty for any branch, or any tag.",
        default="",
        widget=form.Widget.TEXTAREA,
        rows=3,
    )

    @pydantic.model_validator(mode="after")
    def validate_restrictions(self) -> UploadRestrictionsForm:
        upload_restrictions.validate(self.workflow_path_list(), self.stored_ref_type(), self.ref_pattern_list())
        return self

    def ref_pattern_list(self) -> list[str]:
        return _stripped_lines(self.ref_patterns)

    def stored_ref_type(self) -> str:
        ref_type = self.ref_type
        if not isinstance(ref_type, UploadRefType):
            raise ValueError(f"Unsupported ref type: {ref_type}")
        return UPLOAD_REF_TYPES[ref_type]

    def workflow_path_list(self) -> list[str]:
        return _stripped_lines(self.workflow_paths)


# The release settings forms, each of which can be saved for every cycle or for one
type CyclePolicyForm = ComposePolicyForm | FinishPolicyForm | VotePolicyForm

type ProjectViewForm = Annotated[
    ComposePolicyForm
    | EditCycleDatesForm
    | EditMetadataForm
    | EditVersionSchemeForm
    | FinishPolicyForm
    | SecurityForm
    | VotePolicyForm
    | AddCategoryForm
    | RemoveCategoryForm
    | AddLanguageForm
    | RemoveLanguageForm
    | AddExpectedDistributionsForm
    | AddExpectedPurlsForm
    | RemoveExpectedDistributionForm
    | SeedExpectedDistributionsForm
    | ClearCycleOverrideForm
    | MoveCycleOverridesForm
    | RemoveCycleOverridesForm,
    form.DISCRIMINATOR,
]
