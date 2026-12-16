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

from typing import Annotated, Any, Literal

import pydantic

from . import safe, schema


class AnnounceWhenReady(schema.Strict):
    kind: Literal["announce_when_ready"] = "announce_when_ready"
    announced: bool = False
    message: str = "Waiting for the release to be ready to announce."


class CapApprovalResolve(schema.Strict):
    kind: Literal["cap_approval_resolve"] = schema.Field(alias="kind")


class DistributionStatusCheck(schema.Strict):
    """Result of the task to check pending distribution statuses."""

    kind: Literal["distribution_status"] = schema.Field(alias="kind")


class DistributionWorkflow(schema.Strict):
    """Result of the task to run a Github workflow."""

    kind: Literal["distribution_workflow"] = schema.Field(alias="kind")
    name: str = schema.description("The name of the action being performed")
    run_id: int = schema.description("The ID of the workflow run")
    url: str = schema.description("The URL of the workflow run")


class DistributionWorkflowStatus(schema.Strict):
    """Result of the task to update Github workflow statuses."""

    kind: Literal["distribution_workflow_status"] = schema.Field(alias="kind")


class DistCheck(schema.Strict):
    kind: Literal["dist_check"] = "dist_check"
    # How many times the task has waited for files not yet on the download servers
    attempts: int = 0
    message: str = "Waiting to check the release files."


class DownloadsCheck(schema.Strict):
    kind: Literal["downloads_check"] = "downloads_check"
    cursor: int = 0
    waiting_for: str | None = None
    total: int = 0
    available: bool = False
    message: str = "Waiting for downloads to become available."


class HashingCheck(schema.Strict):
    """Result of the task to check the hash of a file."""

    kind: Literal["hashing_check"] = schema.Field(alias="kind")
    hash_algorithm: str = schema.description("The hash algorithm used")
    hash_value: str = schema.description("The hash value of the file")
    hash_file_path: str = schema.description("The path to the hash file")


class KeyserverKey(schema.Strict):
    fingerprint: str
    state: Literal["checking", "uploading", "visible", "failed"]
    since: str
    reason: str = ""


class KeyserverUpload(schema.Strict):
    kind: Literal["keyserver_upload"] = "keyserver_upload"
    revision_number: str | None = None
    keys: list[KeyserverKey] = schema.factory(list)
    message: str = ""


class MessageSend(schema.Strict):
    """Result of the task to send an email."""

    kind: Literal["message_send"] = schema.Field(alias="kind")
    mid: str = schema.description("The message ID of the email")
    mail_send_warnings: list[str] = schema.description("Warnings from the mail server")


class SBOMGenerateCycloneDX(schema.Strict):
    """Result of the task to generate a CycloneDX SBOM."""

    kind: Literal["sbom_generate_cyclonedx"] = schema.Field(alias="kind")
    msg: str = schema.description("The message from the SBOM generation")


class VulnerabilityDetails(schema.Lax):
    # Copied from atr/sbom/models/osv.py
    id: str
    summary: str | None = None
    details: str | None = None
    references: list[dict[str, Any]] | None = None
    severity: list[dict[str, Any]] | None = None
    published: str | None = None
    modified: str
    affected: list[dict[str, Any]] | None = None
    database_specific: dict[str, Any] = schema.Field(default={})


class CdxVulnerabilityDetail(schema.Lax):
    # Copied from atr/sbom/models/osv.py
    bom_ref: str | None = schema.Field(default=None, alias="bom-ref")
    id: str
    source: dict[str, str] | None = None
    description: str | None = None
    detail: str | None = None
    advisories: list[dict[str, str]] | None = None
    cwes: list[int] | None = None
    published: str | None = None
    updated: str | None = None
    affects: list[dict[str, str]] | None = None
    ratings: list[dict[str, str | float]] | None = None


CdxVulnAdapter = pydantic.TypeAdapter(CdxVulnerabilityDetail)


class OSVComponent(schema.Strict):
    purl: str = schema.description("Package URL")
    vulnerabilities: list[VulnerabilityDetails] = schema.description("Vulnerabilities found")


class SBOMOSVScan(schema.Strict):
    kind: Literal["sbom_osv_scan"] = schema.Field(alias="kind")
    project_key: safe.ProjectKey = schema.description("Project name")
    version_key: safe.VersionKey = schema.description("Version name")
    revision_number: safe.RevisionNumber = schema.description("Revision number")
    bom_version: int | None = schema.Field(
        default=None, strict=False, description="BOM Version produced with scan results"
    )
    file_path: str = schema.description("Absolute path to the scanned SBOM file")
    new_file_path: str = schema.Field(default="", strict=False, description="Absolute path to the updated SBOM file")
    components: list[OSVComponent] = schema.description("Components with vulnerabilities")
    ignored: list[str] = schema.description("Components ignored")


class SbomQsScore(schema.Strict):
    category: str
    feature: str
    score: float | int
    max_score: float | int
    description: str
    ignored: bool


class SbomQsFile(schema.Strict):
    file_name: str
    spec: str
    spec_version: str
    file_format: str
    avg_score: float | int
    num_components: int
    creation_time: str
    gen_tool_name: str
    gen_tool_version: str
    scores: list[SbomQsScore]


class SbomQsCreationInfo(schema.Strict):
    name: str
    version: str
    scoring_engine_version: str
    vendor: str


class SbomQsReport(schema.Strict):
    run_id: str
    timestamp: str
    creation_info: SbomQsCreationInfo
    files: list[SbomQsFile]


class SBOMAugment(schema.Strict):
    kind: Literal["sbom_augment"] = schema.Field(alias="kind")
    path: str = schema.description("The path to the augmented SBOM file")
    bom_version: int | None = schema.Field(
        default=None,
        strict=False,
        description="BOM Version produced by the augment task, if any augmentations were applied",
    )


class SBOMConvert(schema.Strict):
    kind: Literal["sbom_convert"] = schema.Field(alias="kind")
    path: str = schema.description("The path to the converted SBOM file")
    bom_version: int | None = schema.Field(
        default=None,
        strict=False,
        description="BOM Version produced by the convert task",
    )


class SBOMGenerate(schema.Strict):
    kind: Literal["sbom_generate"] = schema.Field(alias="kind")
    path: str = schema.description("The path to the generated SBOM file, relative to the release directory")
    bom_version: int | None = schema.Field(
        default=None,
        strict=False,
        description="BOM Version produced by the augmentation, if any augmentations were applied",
    )
    revision_number: str | None = schema.Field(
        default=None,
        description="The number of the new revision containing the generated SBOM file",
    )


class SBOMHeatmapRow(schema.Strict):
    key: str
    purl: str
    source_purls: list[str]
    name: str
    ecosystem: str
    version: str | None
    artifacts: list[str]
    advisory_status: Literal["found", "none", "version_unknown", "unsupported", "not_found", "failed"]
    advisories: list[str] = schema.factory(list)
    published_at: str | None = None
    repository_url: str | None = None
    source_repo: str | None = None
    repository_source: Literal["deps.dev", "ecosyste.ms", "gitbox_mirror"] | None = None
    latest_release_at: str | None = None
    latest_release_version: str | None = None
    rankings_average: float | None = None
    archived: bool | None = None
    dds: float | None = None
    active_maintainers: int | None = None
    governance_files: int | None = None
    maintained: int | None = None
    scorecard_date: str | None = None
    criticality: float | None = None
    health: float | None = None
    health_inputs: int = 0
    risk: float | None = None


class SBOMHeatmapSbom(schema.Strict):
    artifact_path: str
    sbom_url: str
    sha256: str | None = None
    retrieved_at: str | None = None
    components: int = 0
    files: int = 0
    packages: int = 0
    error: str | None = None


class SBOMHeatmap(schema.Strict):
    kind: Literal["sbom_heatmap"] = "sbom_heatmap"
    analysis_version: int
    generated_at: str
    sboms: list[SBOMHeatmapSbom]
    rows: list[SBOMHeatmapRow]
    sources: dict[str, str]
    attribution: str


class SBOMQsScore(schema.Strict):
    kind: Literal["sbom_qs_score"] = schema.Field(alias="kind")
    project_key: safe.ProjectKey = schema.description("Project name")
    version_key: safe.VersionKey = schema.description("Version name")
    revision_number: safe.RevisionNumber = schema.description("Revision number")
    file_path: safe.RelPath = schema.description("Relative path to the scored SBOM file")
    report: SbomQsReport


class SBOMToolScore(schema.Strict):
    kind: Literal["sbom_tool_score"] = schema.Field(alias="kind")
    project_key: safe.ProjectKey = schema.description("Project name")
    version_key: safe.VersionKey = schema.description("Version name")
    revision_number: safe.RevisionNumber = schema.description("Revision number")
    bom_version: int | None = schema.Field(default=None, strict=False, description="BOM Version scanned")
    prev_bom_version: int | None = schema.Field(
        default=None, strict=False, description="BOM Version from previous release"
    )
    file_path: safe.RelPath = schema.description("Relative path to the scored SBOM file")
    warnings: list[str] = schema.description("Warnings from the SBOM tool")
    errors: list[str] = schema.description("Errors from the SBOM tool")
    outdated: list[str] | str | None = schema.description("Outdated tool(s) from the SBOM tool")
    license_warnings: list[str] | None = schema.Field(
        default=[], strict=False, description="License warnings found in the SBOM"
    )
    license_errors: list[str] | None = schema.Field(
        default=[], strict=False, description="License errors found in the SBOM"
    )
    vulnerabilities: list[str] | None = schema.Field(
        default=None, strict=False, description="Vulnerabilities found in the SBOM"
    )
    prev_licenses: list[str] | None = schema.Field(
        default=None, strict=False, description="Licenses from previous release"
    )
    prev_vulnerabilities: list[str] | None = schema.Field(
        default=None, strict=False, description="Vulnerabilities from previous release"
    )
    atr_props: list[dict[str, str]] | None = schema.Field(
        default=None, strict=False, description="ATR properties found in the SBOM"
    )
    cli_errors: list[str] | None = schema.description("Errors from the CycloneDX CLI")


class SvnImportFiles(schema.Strict):
    """Result of the task to import files from SVN."""

    kind: Literal["svn_import"] = schema.Field(alias="kind")
    msg: str = schema.description("The message from the SVN import")


class ReleaseFinalise(schema.Strict):
    kind: Literal["release_finalise"] = schema.Field(alias="kind")
    audit_events: int = schema.description("The number of audit log events recorded for the release")
    message: str = schema.description("A short status message describing the finalisation outcome")


class SvnPublish(schema.Strict):
    """Result of the task to publish a release preview to SVN."""

    kind: Literal["svn_publish"] = schema.Field(alias="kind")
    svn_revision: int = schema.description("The SVN revision number that the publish landed in")
    message: str = schema.description("A short status message describing the publish outcome")


class SvnUnpublish(schema.Strict):
    """Result of the task to remove an archived release from the SVN dist area."""

    kind: Literal["svn_unpublish"] = schema.Field(alias="kind")
    svn_revision: int | None = schema.description("The SVN revision the removal landed in, or None if nothing remained")
    message: str = schema.description("A short status message describing the removal outcome")
    # Files left in dist that may need manual cleanup.
    leftover: list[str] = schema.factory(list)


class VoteAutoResolve(schema.Strict):
    """Result of the task to automatically resolve a vote."""

    kind: Literal["vote_auto_resolve"] = schema.Field(alias="kind")
    resolved: bool = schema.description("Whether the vote was actually resolved by this task")
    vote_result: Literal["passed", "failed"] | None = schema.description("The decision posted")
    skip_reason: str | None = schema.description("The reason why the resolution was skipped")
    success_message: str | None = schema.description("Writer success message")
    error_message: str | None = schema.description("Writer error message")


class VoteEndNotify(schema.Strict):
    """Result of the task to notify the initiator that a vote has ended."""

    kind: Literal["vote_end_notify"] = schema.Field(alias="kind")
    sent: bool = schema.description("Whether a reminder email was actually sent")
    skip_reason: str | None = schema.description("The reason the reminder was skipped, if present")
    mid: str | None = schema.description("The message ID of the reminder email as sent")
    mail_send_warnings: list[str] = schema.description("Warnings from the mail server")


class VoteInitiate(schema.Strict):
    """Result of the task to initiate a vote."""

    kind: Literal["vote_initiate"] = schema.Field(alias="kind")
    message: str = schema.description("The message from the vote initiation")
    email_to: str = schema.description("The email To address the vote was sent to")
    vote_end: str = schema.description("The date and time the vote ends")
    subject: str = schema.description("The subject of the vote email")
    mid: str | None = schema.description("The message ID of the vote email")
    mail_send_warnings: list[str] = schema.description("Warnings from the mail server")


class Maintenance(schema.Strict):
    """Result of the task to run scheduled maintenance."""

    kind: Literal["maintenance"] = schema.Field(alias="kind")


class MetadataUpdate(schema.Strict):
    """Result of the task to update metadata from Whimsy."""

    kind: Literal["metadata_update"] = schema.Field(alias="kind")
    added_count: int = schema.description("Number of committees and projects added")
    updated_count: int = schema.description("Number of committees and projects updated")


Results = Annotated[
    AnnounceWhenReady
    | CapApprovalResolve
    | DistCheck
    | DistributionStatusCheck
    | DistributionWorkflow
    | DistributionWorkflowStatus
    | DownloadsCheck
    | HashingCheck
    | KeyserverUpload
    | Maintenance
    | MessageSend
    | MetadataUpdate
    | ReleaseFinalise
    | SBOMAugment
    | SBOMConvert
    | SBOMGenerate
    | SBOMGenerateCycloneDX
    | SBOMHeatmap
    | SBOMOSVScan
    | SBOMQsScore
    | SBOMToolScore
    | SvnImportFiles
    | SvnPublish
    | SvnUnpublish
    | VoteAutoResolve
    | VoteEndNotify
    | VoteInitiate,
    schema.Field(discriminator="kind"),
]

ResultsAdapter = pydantic.TypeAdapter(Results)
