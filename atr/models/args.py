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

from typing import Annotated, Any

import pydantic

from . import github, mail, safe, schema


class AnnounceWhenReady(schema.Strict):
    """Arguments for the task to announce a release once it can be announced."""

    asf_uid: str = schema.description("ASF UID of the user who queued the announcement")
    fullname: str = schema.description("Full name of the user who queued the announcement")
    project_key: safe.ProjectKey = schema.description("Project key in ATR")
    version_key: safe.VersionKey = schema.description("Version key in ATR")
    revision_number: safe.RevisionNumber = schema.description("Revision the announcement was written for")
    email_to: str = schema.description("To address for the announcement")
    email_cc: list[str] = schema.factory(list)
    email_bcc: list[str] = schema.factory(list)
    body: str = schema.description("Body of the announcement")
    subject_template_hash: str = schema.description("Hash of the subject template when the announcement was queued")
    auto_archive_prior: bool = False


class AuditSealArgs(schema.Strict):
    asf_uid: str


class CapApprovalResolveArgs(schema.Strict):
    approval_request_id: int = schema.description("The ApprovalRequest row to resolve")
    attempt: int = pydantic.Field(default=0, description="The current resolve attempt count")


class CatalogSiteGenerate(schema.Strict):
    """Arguments for the task to regenerate the static release catalog site."""

    asf_uid: str = schema.description("ASF UID on whose behalf the site is regenerated")
    project_key: str | None = pydantic.Field(
        default=None, description="Regenerate just this project's subtree; null rebuilds the committee or whole site"
    )
    committee_key: str | None = pydantic.Field(
        default=None, description="Regenerate just this committee and its projects; null rebuilds the whole site"
    )


class ConvertCycloneDX(schema.Strict):
    """Arguments for the task to convert an artifact to a CycloneDX SBOM."""

    artifact_path: safe.StatePath = schema.description("Absolute path to the artifact")
    output_path: safe.StatePath = schema.description("Absolute path where the generated SBOM JSON should be written")
    revision: safe.RevisionNumber = schema.description("Revision number")


class DistributionWorkflow(schema.Strict):
    """Arguments for the task to start a GitHub Actions distribution workflow."""

    namespace: str = schema.description("Namespace to distribute to")
    package: safe.PackageName = schema.description("Package to distribute")
    version: safe.VersionKey = schema.description("Version to distribute")
    staging: bool = schema.description("Whether this is a staging distribution")
    project_key: safe.ProjectKey = schema.description("Project key in ATR")
    version_key: safe.VersionKey = schema.description("Version key in ATR")
    phase: str = schema.description("Release phase in ATR")
    asf_uid: str = schema.description("ASF UID of the user triggering the workflow")
    committee_key: str = schema.description("Committee key in ATR")
    platform: str = schema.description("Distribution platform")
    arguments: dict[str, str] = schema.description("Workflow arguments")
    name: str = schema.description("Name of the run")


class DistributionStatusCheckArgs(schema.Strict):
    """Arguments for the task to re-check distribution statuses."""

    next_schedule_seconds: int = pydantic.Field(default=0, description="The next scheduled time")
    asf_uid: str = schema.description("ASF UID of the user triggering the workflow")


class DistCheck(schema.Strict):
    """Arguments for checking a release published to dist outside ATR."""

    project_key: safe.ProjectKey = schema.description("Project key")
    version_key: safe.VersionKey = schema.description("Version key")


class DownloadsCheck(schema.Strict):
    publish_task_id: int


class FileArgs(schema.Strict):
    """Arguments for SBOM file processing tasks."""

    project_key: safe.ProjectKey = schema.description("Project key")
    version_key: safe.VersionKey = schema.description("Version key")
    revision_number: safe.RevisionNumber = schema.description("Revision number")
    file_path: safe.RelPath = schema.description("Relative path to the SBOM file")
    asf_uid: str | None = None


class ScoreArgs(FileArgs):
    """Arguments for SBOM file scoring tasks."""

    previous_release_version: safe.VersionKey | None = schema.description("Previous release version")


class GateDecision(schema.Strict):
    request_id: int = schema.description("The GateRequest row whose decision to send to GitHub")


class GenerateCycloneDX(schema.Strict):
    """Arguments for the task to generate a CycloneDX SBOM from an artifact."""

    artifact_path: safe.StatePath = schema.description("Absolute path to the artifact")
    output_path: safe.StatePath = schema.description("Absolute path where the generated SBOM JSON should be written")
    source_name: safe.RelPath | None = schema.Field(
        default=None, description="Path of the artifact within the revision, used to name the root component"
    )
    source_version: safe.VersionKey | None = schema.Field(
        default=None, description="Release version of the artifact, used to version the root component"
    )


class Initiate(schema.Strict):
    """Arguments for the task to start a vote."""

    release_key: str = schema.description("The key of the release to vote on")
    email_to: pydantic.EmailStr = schema.description("The mailing list To address")
    vote_duration: int = schema.description("Duration of the vote in hours")
    initiator_id: str = schema.description("ASF ID of the vote initiator")
    initiator_fullname: str = schema.description("Full name of the vote initiator")
    subject: str = schema.description("Subject line for the vote email")
    body: str = schema.description("Body content for the vote email")
    vote_seq: int | None = None
    revision_number: safe.OptionalRevisionNumber = pydantic.Field(
        default=None,
        description="Revision put to the vote, if recorded",
    )
    email_cc: list[pydantic.EmailStr] = schema.factory(list)
    email_bcc: list[pydantic.EmailStr] = schema.factory(list)
    second_round_email_to: pydantic.EmailStr | None = pydantic.Field(
        default=None,
        description="Optional mailing list To address for an automatically started podling second round vote",
    )
    notify_when_finished: bool = pydantic.Field(
        default=False,
        description="Send a self addressed reminder email when the vote ends",
    )
    automatic_resolve_when_finished: bool = pydantic.Field(
        default=False,
        description="Automatically resolve a Trusted Vote when the voting period ends",
    )
    automatic_publish_when_resolved: bool = pydantic.Field(
        default=False,
        description="Publish the approved revision to SVN automatically when the final approving vote resolves",
    )
    automatic_publish_asf_uid: str | None = pydantic.Field(
        default=None,
        description="ASF UID to attribute automatic SVN publication to",
    )
    download_path_suffix: safe.OptionalRelPath = pydantic.Field(
        default=None,
        description="Optional download path suffix carried to publish when automatic publish is selected",
    )
    release_notes: str = pydantic.Field(
        default="",
        description="Release notes given for the vote, kept for a podling's second round vote email",
    )


class IntegrityCheckArgs(schema.Strict):
    asf_uid: str
    next_schedule_seconds: int = 0


class KeyserverUpload(schema.Strict):
    project_key: safe.ProjectKey = schema.description("Project key in ATR")
    version_key: safe.VersionKey = schema.description("Version key in ATR")
    publish_task_id: int | None = pydantic.Field(default=None, description="SVN publication that queued the task")


class MaintenanceArgs(schema.Strict):
    """Arguments for the task to perform scheduled maintenance."""

    asf_uid: str = schema.description("The ASF UID of the user triggering the maintenance")
    next_schedule_seconds: int = pydantic.Field(default=0, description="The next scheduled time")


class MetricsReport(schema.Strict):
    """Arguments for the task to compute and publish the metrics report."""

    asf_uid: str = schema.description("The ASF UID of the user triggering the report")
    next_schedule_seconds: int = pydantic.Field(default=0, description="The next scheduled time")


class QuarantineArchiveEntry(schema.Strict):
    """An archive entry in a quarantine validation task."""

    rel_path: str
    content_hash: str


class QuarantineValidate(schema.Strict):
    """Arguments for the task to validate a quarantined upload."""

    quarantined_id: int
    archives: list[QuarantineArchiveEntry]
    github_payload: github.TrustedPublisherPayload | None = None
    source_commit: safe.CommitHash | None = None
    declare_sources: bool = True
    # Absent means leave the override alone, and None means clear it, so use model_fields_set to tell them apart
    source_override: str | None = None


def _ensure_footer_enum(value: Any) -> mail.MailFooterCategory | None:
    if isinstance(value, mail.MailFooterCategory):
        return value
    if isinstance(value, str):
        return mail.MailFooterCategory(value)
    else:
        return None


class ReleaseFinalise(schema.Strict):
    asf_uid: str = schema.description("ASF UID of the user who announced the release")
    project_key: safe.ProjectKey = schema.description("Project key in ATR")
    version_key: safe.VersionKey = schema.description("Version key in ATR")
    revision_number: safe.RevisionNumber = schema.description("Published ATR revision number")
    svn_revision: int = schema.description("The SVN revision number that the publish landed in")
    download_path_suffix: safe.OptionalRelPath = pydantic.Field(
        default=None,
        description="Optional path suffix appended under the committee distribution path",
    )
    email_to: str | None = pydantic.Field(default=None, description="The announcement email To address")
    email_cc: list[str] = schema.factory(list)
    email_bcc: list[str] = schema.factory(list)
    audit_until: str = schema.description("Inclusive audit log datetime boundary for the release log")


class SBOMHeatmap(schema.Strict):
    project_key: safe.ProjectKey
    version_key: safe.VersionKey


class Send(schema.Strict):
    """Arguments for the task to send an email."""

    pat_revocation_notice: bool = False
    email_sender: pydantic.EmailStr = schema.description("The email address of the sender")
    email_to: pydantic.EmailStr = schema.description("The email To address")
    subject: str = schema.description("The subject of the email")
    body: str = schema.description("The body of the email")
    in_reply_to: str | None = schema.description("The message ID of the email to reply to")
    email_cc: list[pydantic.EmailStr] = schema.factory(list)
    email_bcc: list[pydantic.EmailStr] = schema.factory(list)
    message_id: str | None = pydantic.Field(default=None, description="Optional bare message ID to use")
    footer_category: Annotated[mail.MailFooterCategory, pydantic.BeforeValidator(_ensure_footer_enum)] = (
        schema.description("The category of email footer to include")
    )

    @pydantic.field_validator("message_id")
    @classmethod
    def _validate_message_id(cls, value: str | None) -> str | None:
        mail.message_id_validate(value)
        return value

    # This is for compatibility with old task workers only
    # TODO: We should be able to remove this eventually
    def as_task_args(self) -> dict[str, Any]:
        task_args = self.model_dump()
        if task_args.get("message_id") is None:
            task_args.pop("message_id", None)
        if not self.pat_revocation_notice:
            task_args.pop("pat_revocation_notice")
        return task_args


class SvnImport(schema.Strict):
    """Arguments for the task to import files from SVN."""

    svn_url: safe.RelPath
    revision: str
    target_subdirectory: str | None
    project_key: safe.ProjectKey
    version_key: safe.VersionKey
    asf_uid: str


class SvnPublish(schema.Strict):
    """Arguments for the task to publish a release preview to SVN."""

    asf_uid: str = schema.description("ASF UID of the user initiating publication")
    project_key: safe.ProjectKey = schema.description("Project key in ATR")
    version_key: safe.VersionKey = schema.description("Version key in ATR")
    revision_number: safe.RevisionNumber = schema.description("Approved ATR revision number to publish")
    vote_thread_url: str | None = pydantic.Field(default=None, description="Vote thread URL at publication request")
    download_path_suffix: safe.OptionalRelPath = pydantic.Field(
        default=None,
        description="Optional path suffix appended under the committee distribution path",
    )


class SvnUnpublish(schema.Strict):
    """Arguments for the task to remove an archived release from the SVN dist area."""

    asf_uid: str = schema.description("ASF UID on whose behalf the removal is committed")
    project_key: safe.ProjectKey = schema.description("Project key in ATR")
    version_key: safe.VersionKey = schema.description("Version key in ATR")


class SyncKeysFromSvn(schema.Strict):
    """Arguments for the task to reflect a committee's SVN KEYS file into ATR."""

    asf_uid: str = schema.description("ASF UID on whose behalf the sync runs")
    committee_key: str = schema.description("Committee whose KEYS file to reflect")


class Update(schema.Strict):
    """Arguments for the task to update metadata from remote data sources."""

    asf_uid: str = schema.description("The ASF UID of the user triggering the update")
    next_schedule_seconds: int = pydantic.Field(default=0, description="The next scheduled time")


class VoteAutoResolve(schema.Strict):
    """Arguments for the task to automatically resolve a vote."""

    release_key: str = schema.description("The release key for the release that the vote belongs to")
    vote_seq: int = schema.description("The vote sequence at the time of scheduling")
    resolver_id: str = schema.description("ASF UID of the user who selected automatic resolution")
    resolver_fullname: str = schema.description("Full name of the resolver, used in the resolution email")


class VoteEndNotify(schema.Strict):
    """Arguments for the task to notify the user that a vote has ended."""

    release_key: str = schema.description("The release key the vote belongs to")
    vote_seq: int = schema.description("The vote sequence at the time of scheduling")
    recipient_id: str = schema.description("ASF UID of the user who opted in to receive the reminder")
    # This property is used to compose the reminder email
    vote_end: str = schema.description("Human readable vote end timestamp announced in the vote email")


class WorkflowStatusCheck(schema.Strict):
    """Arguments for the task to check the status of a GitHub Actions workflow."""

    run_id: int | None = schema.description("Run ID")
    next_schedule_seconds: int = pydantic.Field(default=0, description="The next scheduled time")
    asf_uid: str = schema.description("ASF UID of the user triggering the workflow")
