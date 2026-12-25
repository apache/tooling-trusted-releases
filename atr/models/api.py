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
from collections.abc import Callable, Sequence
from typing import Annotated, Any, Final, Literal, Self, TypeVar

import pydantic

from . import safe, schema, sql, tabulate, validation

T = TypeVar("T")

type TrustedWorkflowPhase = Literal["compose", "vote", "finish"]

_CHECKSUM_EXAMPLE: Final = "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
# The PolicyArgsBase keys that a cycle can set
_CYCLE_FIELDS: Final[frozenset[str]] = (sql.CYCLE_OVERRIDE_FIELDS - {"recipient_defaults"}) | {
    "announce_recipients",
    "vote_recipients",
    "vote_result_recipients",
}
# The policy fields that no route writes, refused by name so the error can say why
_TRUSTED_PUBLISHING_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "github_compose_workflow_path",
        "github_finish_workflow_path",
        "github_repository_branch",
        "github_repository_name",
        "github_vote_workflow_path",
    }
)


class ResultsTypeError(TypeError):
    pass


class CatalogArtifact(schema.Strict):
    artifact_path: str
    classification: str | None
    signature_path: str | None
    checksum_path: str | None
    sbom_path: str | None
    key_fingerprint: str | None
    svn_revision: int | None
    # True when the artifact came through ATR; dated by its date of action
    managed: bool
    dated: datetime.datetime | None
    downloadable: bool
    # Public download URLs: the artifact via the mirror network, its signature,
    # checksum and SBOM from downloads.apache.org. None when the version is not downloadable.
    artifact_url: str | None
    signature_url: str | None
    checksum_url: str | None
    sbom_url: str | None

    @pydantic.field_validator("dated", mode="before")
    @classmethod
    def dated_from_iso(cls, v):
        return datetime.datetime.fromisoformat(v) if isinstance(v, str) else v


class CatalogChecks(schema.Strict):
    # Check results for the release's files, counted by status after the project's ignores
    notes: int
    suggestions: int
    concerns: int
    blockers: int
    exceptions: int
    # When ATR checked the files on dist, for a release it didn't publish. None for one it did,
    # which it checked before the vote
    checked: datetime.datetime | None = None

    @pydantic.field_validator("checked", mode="before")
    @classmethod
    def checked_from_iso(cls, v):
        return datetime.datetime.fromisoformat(v) if isinstance(v, str) else v


class CatalogDistribution(schema.Strict):
    # The platform's display name, such as "Maven Central"
    platform: str
    # The package in the platform's own Package URL type, or None where the platform has none
    purl: str | None
    web_url: str | None


class CatalogBallot(schema.Strict):
    name: str
    asf_uid: str
    choice: Literal["+1", "0", "-1"]
    # As it stood when the ballot was cast
    binding: bool
    cast: datetime.datetime

    @pydantic.field_validator("cast", mode="before")
    @classmethod
    def cast_from_iso(cls, v):
        return datetime.datetime.fromisoformat(v) if isinstance(v, str) else v


class CatalogVoteCount(schema.Strict):
    yes: int = 0
    no: int = 0
    abstain: int = 0


class CatalogVote(schema.Strict):
    started: datetime.datetime | None
    resolved: datetime.datetime | None
    # The revision the vote was held on
    revision: str | None
    binding: CatalogVoteCount
    non_binding: CatalogVoteCount
    # Each voter's last ballot, in the order they were cast
    ballots: Sequence[CatalogBallot]

    @pydantic.field_validator("started", "resolved", mode="before")
    @classmethod
    def times_from_iso(cls, v):
        return datetime.datetime.fromisoformat(v) if isinstance(v, str) else v


class CatalogVersion(schema.Strict):
    version: safe.VersionKey
    # The release's own Package URL, pkg:software-id/apache.org/<project_key>@<version>
    purl: str
    status: Literal["released", "archived"]
    released: datetime.datetime | None
    svn_revision: int | None
    managed: bool
    # The cycle's display label (e.g. "2.x"), or None for versions outside any cycle.
    cycle: str | None
    # The per-version CLE feed, or None when no released-phase record backs this version.
    cle_url: str | None = None
    # The lists.apache.org vote thread, present only for releases voted through ATR.
    vote_thread_url: str | None = None
    # The ballots ATR holds, present only for releases passed by a streamlined vote.
    vote: CatalogVote | None = None
    # ATR's check results, present only for releases whose files came through ATR.
    checks: CatalogChecks | None = None
    # The packages the release was published as elsewhere, as declared to ATR
    distributions: Sequence[CatalogDistribution] = ()
    artifacts: Sequence[CatalogArtifact]

    @pydantic.field_validator("released", mode="before")
    @classmethod
    def released_from_iso(cls, v):
        # Strict mode won't coerce on its own, so accept the ISO string a JSON
        # round-trip leaves behind (e.g. validate_response re-reading our dump).
        return datetime.datetime.fromisoformat(v) if isinstance(v, str) else v


class CatalogCycle(schema.Strict):
    cycle: str
    lifecycle: str | None
    versions: Sequence[CatalogVersion]


class CatalogProjectResults(schema.Strict):
    endpoint: Literal["/catalog/project"] = schema.alias("endpoint")
    project: safe.ProjectKey
    # The project-wide CLE feed covering every cycle and release.
    cle_url: str | None = None
    versions: Sequence[CatalogVersion]
    cycles: Sequence[CatalogCycle]


@dataclasses.dataclass
class ChecksListQuery:
    offset: int = 0
    limit: int = 1000


class ChecksListResults(schema.Strict):
    endpoint: Literal["/checks/list"] = schema.alias("endpoint")
    checks: Sequence[sql.CheckResult]
    checks_revision: safe.RevisionNumber = schema.example("00005")
    current_phase: sql.ReleasePhase = schema.example(sql.ReleasePhase.RELEASE_CANDIDATE)
    count: int

    @pydantic.field_validator("current_phase", mode="before")
    @classmethod
    def current_phase_to_enum(cls, v):
        return sql.ReleasePhase(v) if isinstance(v, str) else v


class ChecksOngoingResults(schema.Strict):
    endpoint: Literal["/checks/ongoing"] = schema.alias("endpoint")
    ongoing: int = schema.example(10)


class CommitteeGetResults(schema.Strict):
    endpoint: Literal["/committee/get"] = schema.alias("endpoint")
    committee: sql.Committee


class CommitteeKeysResults(schema.Strict):
    endpoint: Literal["/committee/keys"] = schema.alias("endpoint")
    keys: Sequence[sql.SigningCertificate]


class CommitteeProjectsResults(schema.Strict):
    endpoint: Literal["/committee/projects"] = schema.alias("endpoint")
    projects: Sequence[sql.Project]


@dataclasses.dataclass
class CommitteesListQuery:
    retired: bool = False


class CommitteesListResults(schema.Strict):
    endpoint: Literal["/committees/list"] = schema.alias("endpoint")
    committees: Sequence[sql.Committee]


class DistributeSshRegisterArgs(schema.Strict):
    publisher: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    ssh_key: str = schema.example("ssh-ed25519 AAAAC3NzaC1lZDI1NTEgH5C9okWi0dh25AAAAIOMqqnkVzrm0SdG6UOoqKLsabl9GKJl")
    phase: TrustedWorkflowPhase = schema.Field(default="compose", json_schema_extra={"examples": ["compose", "finish"]})
    asf_uid: str = schema.example("user")
    project_key: safe.ProjectKey = schema.example("tooling")
    version: safe.VersionKey = schema.example("0.0.1")
    task_id: str = schema.example("32")


class DistributeSshRegisterResults(schema.Strict):
    endpoint: Literal["/distribute/ssh/register"] = schema.alias("endpoint")
    fingerprint: str = schema.example("SHA256:0123456789abcdef0123456789abcdef01234567")
    project: safe.ProjectKey = schema.example("example")
    expires: int = schema.example(1713547200)


class DistributeStatusUpdateArgs(schema.Strict):
    publisher: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    workflow: str = schema.description("Workflow name")
    run_id: str = schema.description("Workflow run ID")
    project_key: safe.ProjectKey = schema.description("Project name in ATR")
    status: str = schema.description("Workflow status")
    message: str = schema.description("Workflow message")


class DistributeStatusUpdateResults(schema.Strict):
    endpoint: Literal["/distribute/task/status"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class DistributionListEntry(schema.Strict):
    platform: str = schema.example("ARTIFACT_HUB")
    owner_namespace: str = schema.default_example("", "example")
    package: str = schema.example("example")
    version: str = schema.example("0.0.1")
    checksum: str | None = schema.default_example(None, _CHECKSUM_EXAMPLE)
    staging: bool = schema.example(False)
    pending: bool = schema.example(False)
    upload_date: datetime.datetime | None = schema.default(None)
    api_url: str | None = schema.default(None)
    web_url: str | None = schema.default(None)

    @pydantic.field_validator("upload_date", mode="before")
    @classmethod
    def upload_date_from_iso(cls, v):
        return datetime.datetime.fromisoformat(v) if isinstance(v, str) else v


class DistributionListResults(schema.Strict):
    endpoint: Literal["/distribution/list"] = schema.alias("endpoint")
    distributions: Sequence[DistributionListEntry]


class DistributionRecordArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    platform: sql.DistributionPlatform = schema.example(sql.DistributionPlatform.ARTIFACT_HUB)
    distribution_owner_namespace: safe.OwnerNamespace | None = schema.default_example(None, "example")
    distribution_package: safe.PackageName = schema.example("example")
    distribution_version: safe.VersionKey = schema.example("0.0.1")
    distribution_checksum: safe.OptionalChecksum = schema.default_example(None, _CHECKSUM_EXAMPLE)
    staging: bool = schema.example(False)
    details: bool = schema.example(False)

    @pydantic.field_validator("platform", mode="before")
    @classmethod
    def platform_to_enum(cls, v):
        if isinstance(v, str):
            try:
                return sql.DistributionPlatform.__members__[v]
            except KeyError:
                raise ValueError(f"'{v}' is not a valid DistributionPlatform")
        return v

    @pydantic.field_serializer("platform")
    def serialise_platform(self, v):
        return v.name if isinstance(v, sql.DistributionPlatform) else v


class DistributionRecordFromWorkflowArgs(schema.Strict):
    asf_uid: str = schema.example("user")
    publisher: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    platform: sql.DistributionPlatform = schema.example(sql.DistributionPlatform.ARTIFACT_HUB)
    distribution_owner_namespace: safe.OwnerNamespace | None = schema.default_example(None, "example")
    distribution_package: safe.PackageName = schema.example("example")
    distribution_version: safe.VersionKey = schema.example("0.0.1")
    phase: TrustedWorkflowPhase = schema.Field(default="compose", json_schema_extra={"examples": ["compose", "finish"]})
    staging: bool = schema.example(False)
    details: bool = schema.example(False)
    task_id: str = schema.example("32")

    @pydantic.field_validator("platform", mode="before")
    @classmethod
    def platform_to_enum(cls, v):
        if isinstance(v, str):
            try:
                return sql.DistributionPlatform.__members__[v]
            except KeyError:
                raise ValueError(f"'{v}' is not a valid DistributionPlatform")
        return v

    @pydantic.field_serializer("platform")
    def serialise_platform(self, v):
        return v.name if isinstance(v, sql.DistributionPlatform) else v


class DistributionRecordFromWorkflowResults(schema.Strict):
    endpoint: Literal["/distribute/record_from_workflow"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class DistributionRecordResults(schema.Strict):
    endpoint: Literal["/distribution/record"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class DistributionStageArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    platform: sql.DistributionPlatform = schema.example(sql.DistributionPlatform.ARTIFACT_HUB)
    distribution_owner_namespace: safe.OwnerNamespace | None = schema.default_example(None, "example")
    distribution_package: safe.PackageName = schema.example("example")
    distribution_version: safe.VersionKey = schema.example("0.0.1")
    distribution_checksum: safe.OptionalChecksum = schema.default_example(None, _CHECKSUM_EXAMPLE)
    details: bool = schema.example(False)

    @pydantic.field_validator("platform", mode="before")
    @classmethod
    def platform_to_enum(cls, v):
        if isinstance(v, str):
            try:
                return sql.DistributionPlatform.__members__[v]
            except KeyError:
                raise ValueError(f"'{v}' is not a valid DistributionPlatform")
        return v

    @pydantic.field_serializer("platform")
    def serialise_platform(self, v):
        return v.name if isinstance(v, sql.DistributionPlatform) else v


class DistributionStageRepositoryArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    repositories: list[str] = schema.example(["https://repository.apache.org/content/repositories/maven-1234"])


class DistributionStageRepositoryResults(schema.Strict):
    endpoint: Literal["/distribution/stage/repository"] = schema.alias("endpoint")
    packages: int = schema.example(12)


class DistributionStageResults(schema.Strict):
    endpoint: Literal["/distribution/stage"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class IgnoreAddArgs(schema.Strict):
    project_key: safe.ProjectKey = schema.example("example")
    release_glob: str | None = schema.default_example(None, "example-0.0.*")
    revision_number: safe.RevisionNumber | None = schema.default_example(None, "00001")
    checker_glob: str | None = schema.default_example(None, "atr.tasks.checks.license.files")
    primary_rel_path_glob: str | None = schema.default_example(None, "apache-example-0.0.1-*.tar.gz")
    member_rel_path_glob: str | None = schema.default_example(None, "apache-example-0.0.1/*.xml")
    status: sql.CheckResultStatusIgnore | None = schema.default_example(None, sql.CheckResultStatusIgnore.CONCERN)
    message_glob: str | None = schema.default_example(None, "sha512 matches for apache-example-0.0.1/*.xml")

    @pydantic.model_validator(mode="after")
    def validate_patterns(self) -> IgnoreAddArgs:
        for pattern in [
            self.release_glob,
            self.checker_glob,
            self.primary_rel_path_glob,
            self.member_rel_path_glob,
            self.message_glob,
        ]:
            if pattern is None:
                continue
            validation.validate_ignore_pattern(pattern)
        return self


class IgnoreAddResults(schema.Strict):
    endpoint: Literal["/ignore/add"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class IgnoreDeleteArgs(schema.Strict):
    project_key: safe.ProjectKey = schema.example("example")
    id: int = schema.example(1)


class IgnoreDeleteResults(schema.Strict):
    endpoint: Literal["/ignore/delete"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class IgnoreListResults(schema.Strict):
    endpoint: Literal["/ignore/list"] = schema.alias("endpoint")
    ignores: Sequence[sql.CheckResultIgnore]


class JwtCreateArgs(schema.Strict):
    asfuid: str = schema.example("user")
    pat: str = schema.example("8M5t4GCU63EdOy4NNXgXn7o-bc-muK8TRg5W-DeBaWY")


class JwtCreateResults(schema.Strict):
    endpoint: Literal["/jwt/create"] = schema.alias("endpoint")
    asfuid: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    expires: int = schema.example(1713547200)


class KeyAddArgs(schema.Strict):
    asfuid: str = schema.example("user")
    key: str = schema.example("-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n...\n-----END PGP PUBLIC KEY BLOCK-----\n")
    committees: list[str] = schema.example(["example"])


class KeyAddResults(schema.Strict):
    endpoint: Literal["/key/add"] = schema.alias("endpoint")
    fingerprint: str = schema.example("0123456789abcdef0123456789abcdef01234567")
    warnings: list[str] = schema.factory(list)


class KeyDeleteArgs(schema.Strict):
    fingerprint: str = schema.example("0123456789abcdef0123456789abcdef01234567")


class KeyDeleteResults(schema.Strict):
    endpoint: Literal["/key/delete"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)
    warnings: list[str] = schema.factory(list)


class KeyGetResults(schema.Strict):
    endpoint: Literal["/key/get"] = schema.alias("endpoint")
    key: sql.SigningCertificate


class KeyPrimaryOrSubkey(schema.Subset):
    fingerprint: str = schema.example("0123456789abcdef0123456789abcdef01234567")
    is_primary: bool
    can_sign: bool = schema.description("Whether its algorithm and flags allow signing, even if expired or revoked.")
    created: datetime.datetime
    expires: datetime.datetime | None = schema.description(
        "When the key expires, which for a subkey is no later than its primary. Null when no expiry was found."
    )
    revoked: bool = schema.description("Whether ATR found a revocation of the key or its primary.")


class KeysUploadArgs(schema.Strict):
    filetext: str = schema.example("-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n...\n-----END PGP PUBLIC KEY BLOCK-----\n")
    committee: str = schema.example("example")


class KeysUploadException(schema.Strict):
    status: Literal["error"] = schema.alias("status")
    key: sql.SigningCertificate | None
    error: str = schema.example("Error message")
    error_type: str = schema.example("KeysUploadError")


class KeysUploadResult(schema.Strict):
    status: Literal["success"] = schema.alias("status")
    key: sql.SigningCertificate


type KeysUploadOutcome = Annotated[
    KeysUploadResult | KeysUploadException,
    schema.discriminator("status"),
]

KeysUploadOutcomeAdapter = pydantic.TypeAdapter(KeysUploadOutcome)


class KeysUploadResults(schema.Strict):
    endpoint: Literal["/keys/upload"] = schema.alias("endpoint")
    results: Sequence[KeysUploadResult | KeysUploadException]
    success_count: int = schema.example(1)
    error_count: int = schema.example(0)
    submitted_committee: safe.CommitteeKey = schema.example("example")
    warnings: list[str] = schema.factory(list)


class KeysUserKey(schema.Subset):
    fingerprint: str = schema.example("0123456789abcdef0123456789abcdef01234567")
    latest_self_signature: datetime.datetime | None = None
    primary_declared_uid: str | None = schema.example("User <user@example.org>")
    secondary_declared_uids: list[str] = schema.default_example([], ["User <user@example.net>"])
    apache_uid: str | None = schema.example("user")
    ascii_armored_key: str = schema.example(
        "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n...\n-----END PGP PUBLIC KEY BLOCK-----\n"
    )
    deleted: datetime.datetime | None = None
    historic_use: bool = False
    committee_keys: list[str] | None = schema.default_example(None, ["example"])
    primary_and_subkeys: list[KeyPrimaryOrSubkey] | None = None


class KeysUserResults(schema.Strict):
    endpoint: Literal["/keys/user"] = schema.alias("endpoint")
    keys: Sequence[KeysUserKey]


class ProjectGetResults(schema.Strict):
    endpoint: Literal["/project/get"] = schema.alias("endpoint")
    project: sql.Project


class RecipientLists(schema.Strict):
    # The cc and bcc of a block of default recipients. A whole block replaces the
    # stored defaults for its action, so an absent cc/bcc clears them
    cc: list[pydantic.EmailStr] = schema.factory(list)
    bcc: list[pydantic.EmailStr] = schema.factory(list)

    def addresses(self) -> list[str]:
        return [str(address) for address in (*self.cc, *self.bcc)]

    def to_address(self) -> str:
        return ""


class RecipientDefaults(RecipientLists):
    # Default email recipients for a vote or an announcement, which also have a "to"
    to: pydantic.EmailStr | None = None

    def addresses(self) -> list[str]:
        return [str(address) for address in (self.to, *self.cc, *self.bcc) if address]

    def to_address(self) -> str:
        return str(self.to) if self.to else ""


class ResultRecipientDefaults(RecipientLists):
    # The default cc and bcc for a vote result, which has no "to" of its own
    @pydantic.model_validator(mode="after")
    def _refuse_repeated_addresses(self) -> Self:
        # An address is a cc or a bcc, never both, as in the settings form
        seen: set[str] = set()
        for address in (*self.cc, *self.bcc):
            if address.lower() in seen:
                raise ValueError(f"Duplicate recipient: {address}")
            seen.add(address.lower())
        return self


class PolicyGetResults(schema.Strict):
    # quart_schema.validate_response runs the response dict (produced by
    # model_dump(mode="json")) back through this model. mode="json" serialises
    # StrEnum values to plain strings, but schema.Strict has strict=True, which
    # rejects strings where a LicenseCheckMode or VoteMode instance is
    # expected. Override to allow string -> enum coercion on revalidation. We
    # keep extra="forbid".
    model_config = pydantic.ConfigDict(
        extra="forbid",
        strict=False,
        validate_assignment=True,
    )

    endpoint: Literal["/policy/get"] = schema.alias("endpoint")
    project_key: safe.ProjectKey
    policy_announce_release_subject: str
    policy_announce_release_template: str
    policy_announce_release_template_url: str
    policy_binary_artifact_paths: list[str]
    policy_github_compose_workflow_path: list[str]
    policy_github_finish_workflow_path: list[str]
    policy_github_repository_branch: str
    policy_github_repository_name: str
    policy_github_vote_workflow_path: list[str]
    policy_license_check_mode: sql.LicenseCheckMode
    policy_vote_recipients: RecipientDefaults
    policy_announce_recipients: RecipientDefaults
    policy_vote_result_recipients: ResultRecipientDefaults
    policy_min_hours: int
    policy_vote_mode: sql.VoteMode = schema.example(sql.VoteMode.EMAIL)
    policy_release_checklist: str
    policy_source_artifact_paths: list[str]
    policy_start_vote_subject: str
    policy_start_vote_template: str
    policy_start_vote_template_url: str
    policy_finish_vote_subject: str
    policy_finish_vote_template: str
    policy_finish_vote_template_url: str
    policy_vote_comment_template: str
    policy_vote_comment_template_url: str


class PolicyArgsBase(schema.Strict):
    """
    Base class to allow one endpoint to take a project key and another not

    The workflow settings on a release policy are not here on purpose. No route
    writes them, and both subclasses refuse them with an error that lists them.
    """

    announce_release_subject: str | None = None
    announce_release_template: str | None = None
    announce_release_template_url: str | None = None
    auto_archive_prior_release: bool | None = None
    binary_artifact_paths: list[str] | None = None
    file_tag_mappings: dict[str, list[str]] | None = None
    license_check_mode: sql.LicenseCheckMode | None = None
    vote_recipients: RecipientDefaults | None = None
    announce_recipients: RecipientDefaults | None = None
    vote_result_recipients: ResultRecipientDefaults | None = None
    download_path_suffix: str | None = None
    min_hours: int | None = None
    release_checklist: str | None = None
    require_version_in_filenames: bool | None = None
    source_artifact_paths: list[str] | None = None
    source_excludes_lightweight: list[str] | None = None
    source_excludes_rat: list[str] | None = None
    rat_excludes_url: str | None = None
    start_vote_subject: str | None = None
    start_vote_template: str | None = None
    start_vote_template_url: str | None = None
    finish_vote_subject: str | None = None
    finish_vote_template: str | None = None
    finish_vote_template_url: str | None = None
    vote_comment_template: str | None = None
    vote_comment_template_url: str | None = None
    vote_mode: sql.VoteMode | None = None

    @pydantic.field_validator("license_check_mode", mode="before")
    @classmethod
    def license_check_mode_to_enum(cls, v):
        if isinstance(v, str):
            try:
                return sql.LicenseCheckMode(v)
            except ValueError:
                raise ValueError(f"'{v}' is not a valid LicenseCheckMode")
        return v

    @pydantic.field_validator("vote_mode", mode="before")
    @classmethod
    def vote_mode_to_enum(cls, v):
        if isinstance(v, str):
            try:
                return sql.VoteMode(v)
            except ValueError:
                raise ValueError(f"'{v}' is not a valid VoteMode")
        return v

    @pydantic.model_validator(mode="after")
    def validate_policy_fields(self) -> Self:
        if self.vote_mode == sql.VoteMode.TRUSTED:
            raise ValueError(
                "Streamlined voting (vote mode trusted) is turned on for the whole committee, on its committee page"
            )
        if self.min_hours is not None:
            validation.validate_policy_min_hours(self.min_hours)

        if self.download_path_suffix is not None:
            validation.validate_download_path_suffix(self.download_path_suffix)

        if self.rat_excludes_url is not None:
            validation.validate_fetch_url(self.rat_excludes_url)

        if self.finish_vote_subject is not None:
            validation.validate_email_subject(self.finish_vote_subject)

        for template_url in (
            self.announce_release_template_url,
            self.start_vote_template_url,
            self.finish_vote_template_url,
            self.vote_comment_template_url,
        ):
            if template_url is not None:
                validation.validate_fetch_url(template_url)

        return self


class PolicyUpdateArgs(PolicyArgsBase):
    project: safe.ProjectKey = schema.example("example")

    @pydantic.model_validator(mode="before")
    @classmethod
    def _refuse_workflow_fields(cls, data: Any) -> Any:
        # Strict would refuse these as unknown keys anyway, but this way the error says
        # where uploads from GitHub Actions are set up
        if not isinstance(data, dict):
            return data
        named = sorted(_TRUSTED_PUBLISHING_FIELDS & set(data))
        if named:
            raise ValueError(
                f"These settings are not accepted: {', '.join(named)}. Uploads from GitHub Actions are"
                " allowed by the project's PMC on its committee page, for workflows in the repositories the"
                " project lists"
            )
        return data


class PolicyUpdateResults(schema.Strict):
    endpoint: Literal["/policy/update"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class ProjectConfigProjectArgs(schema.Strict):
    name: str | None = schema.Field(
        default=None,
        description=(
            "Full project display name, including the 'Apache ' prefix. Required when creating a project; "
            "omit when updating to preserve the current name. The prefix is not added automatically."
        ),
        json_schema_extra={"example": "Apache Maven Filtering"},
    )
    description: str | None = None
    short_description: str | None = None
    homepage: pydantic.HttpUrl | None = None
    lifecycle_page: pydantic.HttpUrl | None = None
    # Can include the version variables in validation.DOWNLOAD_PAGE_VARIABLES
    download_page: str | None = None
    bug_database: pydantic.HttpUrl | None = None
    mailing_lists: pydantic.HttpUrl | None = None
    security_contact: str | None = None
    threat_model_link: pydantic.HttpUrl | None = None
    threat_model_src_link: pydantic.HttpUrl | None = None
    repositories: list[str] | None = None
    standards: list[str] | None = None
    categories: list[str] | None = None
    programming_languages: list[str] | None = None
    # Changing any of these reassigns existing releases to the cycle their
    # version string now maps to
    version_method: sql.VersionMethod | None = None
    version_pattern: str | None = None
    cycle_match: str | None = None
    calver_format: str | None = None
    branch_template: str | None = None

    @pydantic.field_validator("repositories")
    @classmethod
    def _validate_repository_uris(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            validation.validate_uri_list(v, validation.REPOSITORY_URI_SCHEMES)
        return v

    @pydantic.field_validator("standards")
    @classmethod
    def _validate_standard_uris(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            validation.validate_uri_list(v, validation.STANDARD_URI_SCHEMES)
        return v

    @pydantic.field_validator("version_method", mode="before")
    @classmethod
    def version_method_to_enum(cls, v):
        if isinstance(v, str):
            try:
                return sql.VersionMethod(v)
            except ValueError:
                raise ValueError(f"'{v}' is not a valid VersionMethod")
        return v

    @pydantic.model_validator(mode="after")
    def _validate_calver_format(self) -> Self:
        date_format = self.calver_format.strip() if self.calver_format else None
        if date_format is None:
            return self
        # The method must travel with the format, so a file never relies on what ATR already holds
        if self.version_method is not sql.VersionMethod.CALVER:
            raise ValueError("Field 'calver_format' applies only when version_method is 'calver'")
        if self.cycle_match and self.cycle_match.strip():
            raise ValueError("Set either 'calver_format' or 'cycle_match', not both")
        from . import calver

        calver.validate(date_format)
        return self

    @pydantic.field_validator("download_page", mode="after")
    @classmethod
    def _validate_download_page(cls, value: str | None) -> str | None:
        if (value is None) or (not value.strip()):
            return value
        return validation.download_page_template(value)

    @pydantic.model_validator(mode="after")
    def _validate_version_scheme(self) -> Self:
        if ("version_method" in self.model_fields_set) and (self.version_method is None):
            raise ValueError("Field 'version_method' does not accept null")
        for field in ("version_pattern", "cycle_match"):
            value = getattr(self, field)
            if not (isinstance(value, str) and value.strip()):
                continue
            try:
                compiled = validation.compile_project_pattern(value.strip(), captures=True)
            except ValueError as exc:
                raise ValueError(f"Invalid {field} regex: {exc}") from exc
            if (field == "cycle_match") and (compiled.groups < 1):
                raise ValueError("cycle_match must contain at least one capture group")
        return self


class ProjectConfigPolicyArgs(PolicyArgsBase):
    @pydantic.model_validator(mode="before")
    @classmethod
    def _refuse_trusted_publishing_fields(cls, data: Any) -> Any:
        # Strict would refuse these as unknown keys anyway, but the reason deserves
        # saying: a file that anyone with push access can edit is no place to keep
        # what amounts to a credential
        if not isinstance(data, dict):
            return data
        named = sorted(_TRUSTED_PUBLISHING_FIELDS & set(data))
        if named:
            raise ValueError(f"These fields are not accepted through .asf.yaml: {', '.join(named)}")
        return data


class ProjectConfigCycleArgs(PolicyArgsBase):
    """The release settings that differ for one cycle. A null value is the project's value."""

    @pydantic.model_validator(mode="before")
    @classmethod
    def _refuse_project_wide_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        refused = sorted((set(data) & set(PolicyArgsBase.model_fields)) - _CYCLE_FIELDS)
        if refused:
            raise ValueError(f"These settings apply to every cycle, and cannot be set for one: {', '.join(refused)}")
        return data


class ProjectConfigDistributionArgs(schema.Strict):
    platform: sql.DistributionPlatform = schema.example(sql.DistributionPlatform.MAVEN)
    owner_namespace: safe.OwnerNamespace | None = schema.default_example(None, "org.apache.example")
    packages: list[safe.PackageName] = schema.Field(
        min_length=1, json_schema_extra={"example": ["example-core", "example-api"]}
    )
    version: str = schema.default_example("{{VERSION}}", "{{VERSION}}")

    @pydantic.field_validator("platform", mode="before")
    @classmethod
    def platform_to_enum(cls, v):
        if isinstance(v, str):
            try:
                return sql.DistributionPlatform.__members__[v.upper()]
            except KeyError:
                raise ValueError(f"'{v}' is not a valid DistributionPlatform")
        return v

    @pydantic.field_serializer("platform")
    def serialise_platform(self, v):
        return v.name if isinstance(v, sql.DistributionPlatform) else v


class ProjectConfigArgs(schema.Strict):
    project_key: safe.ProjectKey = schema.example("example")
    committee_key: safe.CommitteeKey = schema.example("example")
    project: ProjectConfigProjectArgs | None = None
    policy: ProjectConfigPolicyArgs | None = None
    # Release settings for single cycles, keyed by the text of the cycle. When given they replace
    # every cycle's settings in both sync modes, so a cycle or a key that is left out uses the
    # project's value. When not given they are left alone in merge mode, and removed in full mode
    cycles: dict[str, ProjectConfigCycleArgs] | None = None
    # The project's expected distributions, replaced as a whole when given
    distributions: list[ProjectConfigDistributionArgs] | None = None
    sync_mode: Literal["merge", "full"] = "merge"

    @pydantic.model_validator(mode="after")
    def _validate_security_contact(self) -> Self:
        if self.project is None:
            return self
        contact = self.project.security_contact
        validation.validate_security_contact(str(self.committee_key), contact.strip() if contact else contact)
        return self


class ProjectConfigResults(schema.Strict):
    endpoint: Literal["/project/config"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)
    created: bool = schema.example(False)


@dataclasses.dataclass
class ProjectReleasesQuery:
    offset: int = 0
    limit: int = 1000


class ProjectReleasesResults(schema.Strict):
    endpoint: Literal["/project/releases"] = schema.alias("endpoint")
    releases: Sequence[sql.Release]
    count: int


class ProjectsListResults(schema.Strict):
    endpoint: Literal["/projects/list"] = schema.alias("endpoint")
    projects: Sequence[sql.Project]


class PublisherDistributionRecordArgs(schema.Strict):
    publisher: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    version: safe.VersionKey = schema.example("0.0.1")
    platform: sql.DistributionPlatform = schema.example(sql.DistributionPlatform.ARTIFACT_HUB)
    distribution_owner_namespace: safe.OwnerNamespace | None = schema.default_example(None, "example")
    distribution_package: safe.PackageName = schema.example("example")
    distribution_version: safe.VersionKey = schema.example("0.0.1")
    staging: bool = schema.example(False)
    details: bool = schema.example(False)

    @pydantic.field_validator("platform", mode="before")
    @classmethod
    def platform_to_enum(cls, v):
        if isinstance(v, str):
            try:
                return sql.DistributionPlatform.__members__[v]
            except KeyError:
                raise ValueError(f"'{v}' is not a valid DistributionPlatform")
        return v

    @pydantic.field_serializer("platform")
    def serialise_platform(self, v):
        return v.name if isinstance(v, sql.DistributionPlatform) else v


class PublisherDistributionRecordResults(schema.Strict):
    endpoint: Literal["/publisher/distribution/record"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class SourceDeclaration(schema.Strict):
    relpath: safe.RelPath = schema.example("example-0.0.1-src.tar.gz")
    repository: str = schema.example("apache/example")
    commit: safe.CommitHash = schema.example("0123456789abcdef0123456789abcdef01234567")


class PublisherReleaseAnnounceArgs(schema.Strict):
    publisher: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    version: safe.VersionKey = schema.example("0.0.1")
    revision: safe.RevisionNumber | None = schema.default_example(None, "00005")
    email_to: str = schema.example("dev@example.apache.org")
    body: str = schema.example("The Apache Example team is pleased to announce the release of Example 1.0.0...")
    path_suffix: safe.OptionalRelPath = schema.example("example/1.0.0")


class PublisherReleaseAnnounceResults(schema.Strict):
    endpoint: Literal["/publisher/release/announce"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class PublisherJwtCreateArgs(schema.Strict):
    publisher: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    # The project the workflow is uploading to. Without it the project is found from the workflow path
    project: safe.ProjectKey | None = schema.default_example(None, "example")
    source_commit: safe.OptionalCommitHash = schema.default_example(None, "0123456789abcdef0123456789abcdef01234567")
    # False when the workflow builds from more than one repository, and declares each archive itself
    declare_sources: bool = schema.default_example(True, True)


class PublisherJwtCreateResults(schema.Strict):
    endpoint: Literal["/publisher/jwt/create"] = schema.alias("endpoint")
    asfuid: str = schema.example("user")
    project: safe.ProjectKey = schema.example("example")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    expires: int = schema.example(1713547200)


class PublisherReleaseSourceArgs(schema.Strict):
    publisher: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    project: safe.ProjectKey | None = schema.default_example(None, "example")
    version: safe.VersionKey = schema.example("0.0.1")
    sources: list[SourceDeclaration] = schema.example(
        [
            {
                "relpath": "example-0.0.1-src.tar.gz",
                "repository": "apache/example",
                "commit": "0123456789abcdef0123456789abcdef01234567",
            }
        ]
    )
    expected_revision: safe.RevisionNumber | None = schema.default_example(None, "00003")


class PublisherReleaseSourceResults(schema.Strict):
    endpoint: Literal["/publisher/release/source"] = schema.alias("endpoint")
    revision: sql.Revision


class PublisherSshRegisterArgs(schema.Strict):
    publisher: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    project: safe.ProjectKey | None = schema.default_example(None, "example")
    ssh_key: str = schema.example("ssh-ed25519 AAAAC3NzaC1lZDI1NTEgH5C9okWi0dh25AAAAIOMqqnkVzrm0SdG6UOoqKLsabl9GKJl")
    source_commit: safe.OptionalCommitHash = schema.default_example(None, "0123456789abcdef0123456789abcdef01234567")
    # False when the workflow builds from more than one repository, and declares each archive itself
    declare_sources: bool = schema.default_example(True, True)


class PublisherSshRegisterResults(schema.Strict):
    endpoint: Literal["/publisher/ssh/register"] = schema.alias("endpoint")
    fingerprint: str = schema.example("SHA256:0123456789abcdef0123456789abcdef01234567")
    project: safe.ProjectKey = schema.example("example")
    expires: int = schema.example(1713547200)


class PublisherVoteResolveArgs(schema.Strict):
    publisher: str = schema.example("user")
    jwt: str = schema.example("eyJhbGciOiJIUzI1[...]mMjLiuyu5CSpyHI=")
    version: safe.VersionKey = schema.example("0.0.1")
    resolution: Literal["passed", "failed", "cancelled"] = schema.example("passed")


class PublisherVoteResolveResults(schema.Strict):
    endpoint: Literal["/publisher/vote/resolve"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class ReleaseAnnounceArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("1.0.0")
    revision: safe.RevisionNumber | None = schema.default_example(None, "00005")
    email_to: str = schema.example("dev@example.apache.org")
    email_cc: list[str] = schema.default_example([], ["announce@apache.org"])
    email_bcc: list[str] = schema.default_example([], ["private@example.apache.org"])
    body: str | None = schema.default_example(
        None, "The Apache Example team is pleased to announce the release of Example 1.0.0..."
    )
    path_suffix: safe.OptionalRelPath = schema.example("example/1.0.0")


class ReleaseAnnounceResults(schema.Strict):
    endpoint: Literal["/release/announce"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class ReleaseDraftDeleteArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")


class ReleaseDraftDeleteResults(schema.Strict):
    endpoint: Literal["/release/draft/delete"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class ReleaseCommitArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    # None clears a commit that was given earlier
    commit: safe.OptionalCommitHash = schema.default_example(None, "0123456789abcdef0123456789abcdef01234567")


class ReleaseCommitResults(schema.Strict):
    endpoint: Literal["/release/commit"] = schema.alias("endpoint")
    release: sql.Release


class ReleaseCreateArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")


class ReleaseCreateResults(schema.Strict):
    endpoint: Literal["/release/create"] = schema.alias("endpoint")
    release: sql.Release


class ReleaseDeleteArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")


class ReleaseDeleteResults(schema.Strict):
    endpoint: Literal["/release/delete"] = schema.alias("endpoint")
    deleted: Literal[True] = schema.example(True)


class ReleaseGetResults(schema.Strict):
    endpoint: Literal["/release/get"] = schema.alias("endpoint")
    release: sql.Release

    @pydantic.field_validator("release", mode="before")
    @classmethod
    def _preserve_latest_revision_number(cls, v):
        if isinstance(v, dict):
            data = dict(v)
            lrn = data.pop("latest_revision_number", None)
            allowed = {k: data[k] for k in data if k in sql.Release.model_fields}
            obj = sql.Release(**allowed)
            if lrn is not None:
                setattr(obj, "_latest_revision_number", lrn)
            return obj
        return v


class ReleaseManifestFile(schema.Strict):
    path: str
    size: int | None = schema.description("File size in bytes, or null when unavailable in the retained manifest.")
    digest: str | None = schema.description("SHA3-256 digest prefixed with sha3-256:, or null when not recorded.")
    swhid_dir_inner: str | None = schema.description(
        "SWHID of the archive's extracted inner directory, or null when not recorded."
    )


class ReleaseManifestResults(schema.Strict):
    endpoint: Literal["/release/manifest"] = schema.alias("endpoint")
    project: safe.ProjectKey
    version: safe.VersionKey
    revision: safe.RevisionNumber
    files: Sequence[ReleaseManifestFile] = schema.description(
        "All files in the requested revision, without pagination."
    )


@dataclasses.dataclass
class ReleasePathsQuery:
    offset: int = 0
    limit: int = 1000


class ReleasePathsResults(schema.Strict):
    endpoint: Literal["/release/paths"] = schema.alias("endpoint")
    rel_paths: Sequence[str] = schema.example(["example/0.0.1/example-0.0.1-bin.tar.gz"])
    count: int


class ReleaseRevisionsResults(schema.Strict):
    endpoint: Literal["/release/revisions"] = schema.alias("endpoint")
    revisions: Sequence[sql.Revision]


class ReleaseSourceArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    sources: list[SourceDeclaration] = schema.example(
        [
            {
                "relpath": "example-0.0.1-src.tar.gz",
                "repository": "apache/example",
                "commit": "0123456789abcdef0123456789abcdef01234567",
            }
        ]
    )
    expected_revision: safe.RevisionNumber | None = schema.default_example(None, "00003")


class ReleaseSourceResults(schema.Strict):
    endpoint: Literal["/release/source"] = schema.alias("endpoint")
    revision: sql.Revision


@dataclasses.dataclass
class ReleaseStoreQuery:
    project: str
    version: str
    relpath: str
    expected_revision: str | None = None
    source_commit: str | None = None


class ReleaseStoreResults(schema.Strict):
    endpoint: Literal["/release/store"] = schema.alias("endpoint")
    quarantined: bool
    revision: sql.Revision | None


class ReleaseTrackingArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    # None clears a URL that was given earlier
    url: str | None = schema.default_example(None, "https://github.com/apache/example/issues/1234")

    @pydantic.field_validator("url")
    @classmethod
    def _validate_url(cls, v: str | None) -> str | None:
        if (v is None) or (not v.strip()):
            return None
        return validation.validate_tracking_url(v)


class ReleaseTrackingResults(schema.Strict):
    endpoint: Literal["/release/tracking"] = schema.alias("endpoint")
    release: sql.Release


class ReleaseUploadArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    relpath: safe.RelPath = schema.example("example/0.0.1/example-0.0.1-bin.tar.gz")
    content: str = schema.example("This is the content of the file.")
    expected_revision: safe.RevisionNumber | None = schema.default_example(None, "00003")
    source_commit: safe.OptionalCommitHash = schema.default_example(None, "0123456789abcdef0123456789abcdef01234567")


class ReleaseUploadResults(schema.Strict):
    endpoint: Literal["/release/upload"] = schema.alias("endpoint")
    revision: sql.Revision


@dataclasses.dataclass
class ReleasesListQuery:
    offset: int = 0
    limit: int = 20
    phase: str | None = None


class ReleasesListResults(schema.Strict):
    endpoint: Literal["/releases/list"] = schema.alias("endpoint")
    data: Sequence[sql.Release]
    count: int


class SbomGenerateArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    relpath: safe.RelPath = schema.example("example-0.0.1-bin.tar.gz")


class SbomGenerateResults(schema.Strict):
    endpoint: Literal["/sbom/generate"] = schema.alias("endpoint")
    task: sql.Task


class SignatureProvenanceArgs(schema.Strict):
    signature_file_name: str = schema.example("example-0.0.1-bin.tar.gz.asc")
    signature_asc_text: str = schema.example("-----BEGIN PGP SIGNATURE-----\n\n...\n-----END PGP SIGNATURE-----\n")
    signature_sha3_256: str = schema.example("0123456789abcdef0123456789abcdef01234567")
    project_key: safe.ProjectKey | None = schema.default_example(None, "example")
    version_key: safe.VersionKey | None = schema.default_example(None, "0.0.1")


class SignatureProvenanceKey(schema.Strict):
    committee: str = schema.example("example")


class SignatureProvenanceResults(schema.Strict):
    endpoint: Literal["/signature/provenance"] = schema.alias("endpoint")
    fingerprint: str = schema.example("0123456789abcdef0123456789abcdef01234567")
    key_asc_text: str = schema.example(
        "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n...\n-----END PGP PUBLIC KEY BLOCK-----\n"
    )
    committees_with_artifact: list[SignatureProvenanceKey]


class SshKeyDeleteArgs(schema.Strict):
    fingerprint: str = schema.example("0123456789abcdef0123456789abcdef01234567")


class SshKeyDeleteResults(schema.Strict):
    endpoint: Literal["/ssh-key/delete"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


@dataclasses.dataclass
class SshKeysListQuery:
    offset: int = 0
    limit: int = 20


class SshKeysListResults(schema.Strict):
    endpoint: Literal["/ssh-keys/list"] = schema.alias("endpoint")
    data: Sequence[sql.SSHKey]
    count: int = schema.example(10)


class TaskGetResults(schema.Strict):
    endpoint: Literal["/task/get"] = schema.alias("endpoint")
    task: sql.Task


@dataclasses.dataclass
class TasksListQuery:
    limit: int = 20
    offset: int = 0
    status: str | None = None


class TasksListResults(schema.Strict):
    endpoint: Literal["/admin/tasks/list"] = schema.alias("endpoint")
    data: Sequence[sql.Task]
    count: int = schema.example(10)


class UserInfoResults(schema.Strict):
    endpoint: Literal["/user/info"] = schema.alias("endpoint")
    participant_of: list[str] = schema.example(["committee_key_a", "committee_key_b"])
    member_of: list[str] = schema.example(["committee_key_a"])


class UsersListResults(schema.Strict):
    endpoint: Literal["/users/list"] = schema.alias("endpoint")
    users: Sequence[str] = schema.example(["user1", "user2"])


class VoteCastArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    choice: sql.VoteChoice = schema.example(sql.VoteChoice.YES)
    comment: str = schema.default_example("", "Looks good to me")

    @pydantic.field_validator("choice", mode="before")
    @classmethod
    def choice_to_enum(cls, v):
        if isinstance(v, str):
            try:
                return sql.VoteChoice(v)
            except ValueError:
                raise ValueError(f"'{v}' is not a valid VoteChoice")
        return v

    @pydantic.model_validator(mode="after")
    def comment_required_unless_yes(self) -> Self:
        if (self.choice != sql.VoteChoice.YES) and (not self.comment.strip()):
            raise ValueError("A comment is required when voting 0 or -1")
        return self


class VoteCastResults(schema.Strict):
    endpoint: Literal["/vote/cast"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)
    receipt_email_to: list[str] = schema.example(["dev@example.apache.org"])


class VoteResolveArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    resolution: Literal["passed", "failed", "cancelled"] = schema.example("passed")
    early_reason: str = schema.default_example("", "Fix for a publicly known security issue")


class VoteResolveResults(schema.Strict):
    endpoint: Literal["/vote/resolve"] = schema.alias("endpoint")
    success: Literal[True] = schema.example(True)


class VoteStartArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")
    revision: safe.RevisionNumber | None = schema.default_example(None, "00005")
    email_to: str = schema.example("dev@example.apache.org")
    email_cc: list[str] = schema.default_example([], ["dev@example.apache.org"])
    email_bcc: list[str] = schema.default_example([], ["dev@example.apache.org"])
    vote_duration: int | None = schema.default_example(None, 72)
    subject: str | None = schema.default_example(None, "[VOTE] Apache Example 0.0.1 release")
    body: str | None = schema.default_example(
        None, "The Apache Example team is pleased to announce the release of Example 0.0.1..."
    )
    second_round_email_to: str | None = schema.default_example(None, "general@incubator.apache.org")
    notify_when_finished: bool = schema.default_example(False, False)
    automatic_resolve_when_finished: bool = schema.default_example(False, False)
    automatic_publish_when_resolved: bool = schema.default_example(False, False)
    concerns_noted: list[str] = schema.default_example([], ["atr.tasks.checks.license.headers"])

    @pydantic.field_validator("vote_duration")
    @classmethod
    def validate_vote_duration(cls, v: int | None) -> int | None:
        if v is not None:
            validation.validate_policy_min_hours(v)
        return v


class VoteStartResults(schema.Strict):
    endpoint: Literal["/vote/start"] = schema.alias("endpoint")
    task: sql.Task


class TrustedBallotEntry(schema.Strict):
    voter_asf_uid: str = schema.example("user")
    voter_fullname: str = schema.example("Example User")
    choice: sql.VoteChoice = schema.example(sql.VoteChoice.YES)
    comment: str = schema.default_example("", "Looks good to me")
    is_binding: bool = schema.example(True)
    vote_round: int | None = schema.default_example(None, 1)
    revision_number_at_cast: safe.RevisionNumber = schema.example("00005")
    receipt_message_id: str = schema.example("102ed8a-503db792-79bc789-b8ca87ce@apache.org")
    cast_at: datetime.datetime = schema.example(datetime.datetime(2025, 5, 1, 12, 0, tzinfo=datetime.UTC))


class TrustedVoteSummary(schema.Strict):
    binding_votes_yes: int = schema.example(3)
    binding_votes_no: int = schema.example(0)
    binding_votes_abstain: int = schema.example(0)
    non_binding_votes_yes: int = schema.example(1)
    non_binding_votes_no: int = schema.example(0)
    non_binding_votes_abstain: int = schema.example(0)


class VoteTabulateArgs(schema.Strict):
    project: safe.ProjectKey = schema.example("example")
    version: safe.VersionKey = schema.example("0.0.1")


class VoteTabulateResults(schema.Strict):
    endpoint: Literal["/vote/tabulate"] = schema.alias("endpoint")
    details: tabulate.VoteDetails | None = None
    vote_mode: sql.VoteMode = schema.example(sql.VoteMode.EMAIL)
    vote_seq: int | None = schema.default_example(None, 1)
    trusted_ballots: list[TrustedBallotEntry] | None = None
    trusted_summary: TrustedVoteSummary | None = None
    trusted_passed: bool | None = None


# This is for *Results classes only
# We do NOT put *Args classes here
type Results = Annotated[
    ChecksListResults
    | ChecksOngoingResults
    | CommitteeGetResults
    | CommitteeKeysResults
    | CommitteeProjectsResults
    | CommitteesListResults
    | DistributionListResults
    | DistributionRecordResults
    | DistributeSshRegisterResults
    | IgnoreAddResults
    | IgnoreDeleteResults
    | IgnoreListResults
    | JwtCreateResults
    | KeyAddResults
    | KeyDeleteResults
    | KeyGetResults
    | KeysUploadResults
    | KeysUserResults
    | ProjectGetResults
    | ProjectReleasesResults
    | ProjectsListResults
    | PublisherDistributionRecordResults
    | PublisherReleaseAnnounceResults
    | PublisherReleaseSourceResults
    | PublisherSshRegisterResults
    | PublisherVoteResolveResults
    | ReleaseAnnounceResults
    | ReleaseCommitResults
    | ReleaseCreateResults
    | ReleaseDeleteResults
    | ReleaseDraftDeleteResults
    | ReleaseGetResults
    | ReleasePathsResults
    | ReleaseRevisionsResults
    | ReleaseSourceResults
    | ReleaseStoreResults
    | ReleaseTrackingResults
    | ReleaseUploadResults
    | ReleasesListResults
    | SbomGenerateResults
    | SignatureProvenanceResults
    | SshKeyDeleteResults
    | SshKeysListResults
    | TaskGetResults
    | TasksListResults
    | UserInfoResults
    | UsersListResults
    | VoteCastResults
    | VoteResolveResults
    | VoteStartResults
    | VoteTabulateResults,
    schema.discriminator("endpoint"),
]

ResultsAdapter = pydantic.TypeAdapter(Results)


def validator[T](t: type[T]) -> Callable[[Any], T]:
    def validate(value: Any) -> T:
        obj = ResultsAdapter.validate_python(value)
        if not isinstance(obj, t):
            raise ResultsTypeError(f"Invalid API response: {value}")
        return obj

    return validate


validate_checks_list = validator(ChecksListResults)
validate_checks_ongoing = validator(ChecksOngoingResults)
validate_committee_get = validator(CommitteeGetResults)
validate_committee_keys = validator(CommitteeKeysResults)
validate_committee_projects = validator(CommitteeProjectsResults)
validate_committees_list = validator(CommitteesListResults)
validate_distribution_list = validator(DistributionListResults)
validate_distribution_record = validator(DistributionRecordResults)
validate_distribution_ssh_register = validator(DistributeSshRegisterResults)
validate_ignore_add = validator(IgnoreAddResults)
validate_ignore_delete = validator(IgnoreDeleteResults)
validate_ignore_list = validator(IgnoreListResults)
validate_jwt_create = validator(JwtCreateResults)
validate_key_add = validator(KeyAddResults)
validate_key_delete = validator(KeyDeleteResults)
validate_key_get = validator(KeyGetResults)
validate_keys_upload = validator(KeysUploadResults)
validate_keys_user = validator(KeysUserResults)
validate_project_get = validator(ProjectGetResults)
validate_project_releases = validator(ProjectReleasesResults)
validate_projects_list = validator(ProjectsListResults)
validate_publisher_distribution_record = validator(PublisherDistributionRecordResults)
validate_publisher_release_announce = validator(PublisherReleaseAnnounceResults)
validate_publisher_release_source = validator(PublisherReleaseSourceResults)
validate_publisher_ssh_register = validator(PublisherSshRegisterResults)
validate_publisher_vote_resolve = validator(PublisherVoteResolveResults)
validate_release_announce = validator(ReleaseAnnounceResults)
validate_release_commit = validator(ReleaseCommitResults)
validate_release_create = validator(ReleaseCreateResults)
validate_release_delete = validator(ReleaseDeleteResults)
validate_release_draft_delete = validator(ReleaseDraftDeleteResults)
validate_release_get = validator(ReleaseGetResults)
validate_release_paths = validator(ReleasePathsResults)
validate_release_revisions = validator(ReleaseRevisionsResults)
validate_release_source = validator(ReleaseSourceResults)
validate_release_store = validator(ReleaseStoreResults)
validate_release_tracking = validator(ReleaseTrackingResults)
validate_release_upload = validator(ReleaseUploadResults)
validate_releases_list = validator(ReleasesListResults)
validate_sbom_generate = validator(SbomGenerateResults)
validate_signature_provenance = validator(SignatureProvenanceResults)
validate_ssh_key_delete = validator(SshKeyDeleteResults)
validate_ssh_keys_list = validator(SshKeysListResults)
validate_task_get = validator(TaskGetResults)
validate_tasks_list = validator(TasksListResults)
validate_user_info = validator(UserInfoResults)
validate_users_list = validator(UsersListResults)
validate_vote_cast = validator(VoteCastResults)
validate_vote_resolve = validator(VoteResolveResults)
validate_vote_start = validator(VoteStartResults)
validate_vote_tabulate = validator(VoteTabulateResults)
