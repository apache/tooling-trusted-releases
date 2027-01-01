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

"""The data models to be persisted in the database."""

# NOTE: We can't use symbolic annotations here because sqlmodel doesn't support them
# https://github.com/fastapi/sqlmodel/issues/196
# https://github.com/fastapi/sqlmodel/pull/778/files

import copy
import dataclasses
import datetime
import enum
import hashlib
import ipaddress
import json
import re
from typing import TYPE_CHECKING, Any, Final, Literal, Optional, TypeVar, assert_never, overload

import pydantic
import sqlalchemy
import sqlalchemy.dialects.sqlite as sqlite
import sqlalchemy.event as event
import sqlalchemy.orm as orm
import sqlalchemy.sql.expression as expression
import sqlmodel

from . import results, safe, schema

if TYPE_CHECKING:
    from . import distribution

T = TypeVar("T")

sqlmodel.SQLModel.metadata = sqlalchemy.MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }
)

# Data classes


@dataclasses.dataclass(frozen=True)
class DistributionPlatformValue:
    name: str
    gh_slug: str
    template_url: str
    template_staging_url: str | None = None
    requires_owner_namespace: bool = False
    default_owner_namespace: str | None = None
    # The checksum algorithms the platform publishes for a version. ATR compares checksums only on
    # a platform that has some
    checksum_algorithms: tuple[str, ...] = ()

    @property
    def has_checksum(self) -> bool:
        return bool(self.checksum_algorithms)


# Enumerations


class ApprovalAction(enum.StrEnum):
    ARCHIVE = "archive"
    DELETE = "delete"
    EMAIL_VOTING = "email voting"
    TRUSTED_VOTING = "trusted voting"
    TRUSTED_VOTING_MANUAL_RESOLUTION = "trusted voting manual resolution"
    UNARCHIVE = "unarchive"


class ApprovalStatus(enum.StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    COMPLETED = "completed"
    FAILED = "failed"


class BannerLevel(enum.StrEnum):
    # What kind of message the site banner carries, which decides its colour
    INFO = "info"
    NEUTRAL = "neutral"
    SUCCESS = "success"
    WARNING = "warning"
    DANGER = "danger"

    @property
    def alert_class(self) -> str:
        # Bootstrap calls its grey "secondary", and names the other alerts as we do
        return "alert-secondary" if (self is BannerLevel.NEUTRAL) else f"alert-{self.value}"


class CheckResultStatus(enum.StrEnum):
    BLOCKER = "blocker"
    CONCERN = "concern"
    EXCEPTION = "exception"
    NOTE = "note"
    SUGGESTION = "suggestion"


class CheckResultStatusIgnore(enum.StrEnum):
    CONCERN = "concern"
    EXCEPTION = "exception"
    SUGGESTION = "suggestion"

    @classmethod
    def from_form_field(cls, status: str) -> "CheckResultStatusIgnore | None":
        match status:
            case "None":
                return None
            case "CheckResultStatusIgnore.CONCERN":
                return cls.CONCERN
            case "CheckResultStatusIgnore.EXCEPTION":
                return cls.EXCEPTION
            case "CheckResultStatusIgnore.SUGGESTION":
                return cls.SUGGESTION
            case _:
                raise ValueError(f"Invalid status: {status}")

    def to_form_field(self) -> str:
        return f"CheckResultStatusIgnore.{self.value.upper()}"


CHECK_RESULT_IGNORABLE_STATUSES: Final[tuple[CheckResultStatus, ...]] = tuple(
    CheckResultStatus(status.value) for status in CheckResultStatusIgnore
)
CHECK_RESULT_NON_NOTE_STATUSES: Final[tuple[CheckResultStatus, ...]] = tuple(
    status for status in CheckResultStatus if (status != CheckResultStatus.NOTE)
)


class DistributionPlatform(enum.Enum):
    ARTIFACT_HUB = DistributionPlatformValue(
        name="Artifact Hub",
        gh_slug="artifacthub",
        template_url="https://artifacthub.io/api/v1/packages/helm/{owner_namespace}/{package}/{version}",
        template_staging_url="https://staging.artifacthub.io/api/v1/packages/helm/{owner_namespace}/{package}/{version}",
        requires_owner_namespace=True,
        checksum_algorithms=("sha256",),
    )
    DOCKER_HUB = DistributionPlatformValue(
        name="Docker Hub",
        gh_slug="dockerhub",
        template_url="https://hub.docker.com/v2/namespaces/{owner_namespace}/repositories/{package}/tags/{version}",
        # TODO: Need to use staging tags?
        # template_staging_url="https://hub.docker.com/v2/namespaces/{owner_namespace}/repositories/{package}/tags/{version}",
        default_owner_namespace="library",
        checksum_algorithms=("sha256",),
    )
    # GITHUB = DistributionPlatformValue(
    #     name="GitHub",
    #     gh_slug="github",
    #     template_url="https://api.github.com/repos/{owner_namespace}/{package}/releases/tags/v{version}",
    #     # Combine with {"prerelease": true}
    #     template_staging_url="https://api.github.com/repos/{owner_namespace}/{package}/releases",
    #     requires_owner_namespace=True,
    # )
    MAVEN = DistributionPlatformValue(
        name="Maven Central",
        gh_slug="mavencentral",
        template_url="https://repo1.maven.org/maven2/{owner_namespace}/{package}/maven-metadata.xml",
        # Below is the old template using the maven search API - but the index isn't updated quickly enough for us
        # template_url="https://search.maven.org/solrsearch/select?q=g:{owner_namespace}+AND+a:{package}+AND+v:{version}&core=gav&rows=20&wt=json",
        template_staging_url="https://repository.apache.org/content/groups/staging/{owner_namespace}/{package}/maven-metadata.xml",
        # template_staging_url="https://repository.apache.org:4443/repository/maven-staging/{owner_namespace}/{package}/maven-metadata.xml",
        # https://repository.apache.org/content/repositories/orgapachePROJECT-NNNN/
        # There's no JSON, but each individual package has maven-metadata.xml
        requires_owner_namespace=True,
    )
    NPM = DistributionPlatformValue(
        name="npm",
        gh_slug="npm",
        # TODO: Need to parse dist-tags
        template_url="https://registry.npmjs.org/{package}",
        checksum_algorithms=("sha1", "sha512"),
    )
    NPM_SCOPED = DistributionPlatformValue(
        name="npm (scoped)",
        gh_slug="npm",
        # TODO: Need to parse dist-tags
        template_url="https://registry.npmjs.org/@{owner_namespace}/{package}",
        requires_owner_namespace=True,
        checksum_algorithms=("sha1", "sha512"),
    )
    PYPI = DistributionPlatformValue(
        name="PyPI",
        gh_slug="pypi",
        template_url="https://pypi.org/pypi/{package}/{version}/json",
        template_staging_url="https://test.pypi.org/pypi/{package}/{version}/json",
    )


class DistributionStatus(enum.StrEnum):
    # CHECKING until the platform shows the package, FOUND once it does. IGNORED is a release
    # manager's decision not to wait for it on this release. DECLARED is a package recorded during
    # compose on a platform whose staging ATR can't see, which isn't looked for until the vote passes
    CHECKING = "checking"
    DECLARED = "declared"
    FOUND = "found"
    IGNORED = "ignored"


class DistRuleKind(enum.StrEnum):
    # How the dist watcher's decomposer reads a row. Each kind corresponds to a hard-coded
    # table or frozenset previously held in svn/dist.py
    PROJECT_REMAP = "project_remap"
    GROUPING_BUCKET = "grouping_bucket"
    COMMITTEE_BUCKET = "committee_bucket"
    EXCLUDED_PART = "excluded_part"
    NAME_BUILD_SUFFIX = "name_build_suffix"
    AIRFLOW_PROVIDER_AREA = "airflow_provider_area"


class GateStatus(enum.StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class KeyOperation(enum.StrEnum):
    DELETE = "delete"
    RESTORE = "restore"
    REVISE = "revise"


class KeyRole(enum.StrEnum):
    ADMIN = "admin"
    SERVICE = "service"
    USER = "user"


class KeysMode(enum.StrEnum):
    # How a committee's published KEYS file is kept in step with ATR. AUTOMATIC lets ATR
    # own the file and push it to SVN whenever the keys change; MANUAL keeps the keys in
    # ATR but leaves publication to a human; REFLECT treats SVN as the source of truth, so
    # the dist watcher pulls external KEYS changes back into ATR and ATR never pushes.
    AUTOMATIC = "automatic"
    MANUAL = "manual"
    REFLECT = "reflect"


class LicenseCheckMode(enum.StrEnum):
    RAT = "RAT"
    LIGHTWEIGHT = "Lightweight"
    PRE_CHECKED = "Pre-checked"

    @classmethod
    def _missing_(cls, value: object) -> "LicenseCheckMode | None":
        return cls.RAT if (value == "Both") else None


class NotificationLevel(enum.StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class ProjectStatus(enum.StrEnum):
    ACTIVE = "active"
    DORMANT = "dormant"
    RETIRED = "retired"
    STANDING = "standing"


class UpdateType(enum.StrEnum):
    MANUAL = "manual"
    BOOTSTRAP = "bootstrap"
    ASFYAML = "asfyaml"
    ASFYAML_FULL = "asfyaml_full"


class QuarantineStatus(enum.Enum):
    STAGING = "STAGING"
    PENDING = "PENDING"
    FAILED = "FAILED"
    ACKNOWLEDGED = "ACKNOWLEDGED"


class ReleasePhase(enum.StrEnum):
    # TODO: Rename these to the UI names?
    # COMPOSE, VOTE, FINISH, "DISTRIBUTE"
    # Compose a draft
    # Vote on a candidate
    # Finish a preview
    # Distribute a (finished) release
    # Step 1: The candidate files are added from external sources and checked by ATR
    RELEASE_CANDIDATE_DRAFT = "release_candidate_draft"
    # Step 2: The project members are voting on the candidate release
    RELEASE_CANDIDATE = "release_candidate"
    # Step 3: The release files are being put in place
    RELEASE_PREVIEW = "release_preview"
    # Step 4: The release has been announced
    RELEASE = "release"


class TaskStatus(enum.StrEnum):
    """Status of a task in the task queue."""

    QUEUED = "queued"
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    BROKEN = "broken"


class TaskType(enum.StrEnum):
    ANNOUNCE_WHEN_READY = "announce_when_ready"
    ARCHIVE_COMPARISON = "archive_comparison"
    AUDIT_SEAL = "audit_seal"
    CAP_APPROVAL_RESOLVE = "cap_approval_resolve"
    CATALOG_SITE_GENERATE = "catalog_site_generate"
    COMPARE_SOURCE_TREES = "compare_source_trees"
    DISTRIBUTION_STATUS = "distribution_status"
    DISTRIBUTION_WORKFLOW = "distribution_workflow"
    DIST_CHECK = "dist_check"
    DOWNLOADS_CHECK = "downloads_check"
    EXCLUSIONS_CHECK = "exclusions_check"
    GATE_DECISION = "gate_decision"
    HAS_SBOM = "has_sbom"
    HASHING_CHECK = "hashing_check"
    INTEGRITY_CHECK = "integrity_check"
    KEYSERVER_CHECK = "keyserver_check"
    KEYSERVER_UPLOAD = "keyserver_upload"
    KEYS_IMPORT_FILE = "keys_import_file"
    LICENSE_FILES = "license_files"
    LICENSE_HEADERS = "license_headers"
    LICENSE_THIRD_PARTY = "license_third_party"
    MAINTENANCE = "maintenance"
    MESSAGE_SEND = "message_send"
    METADATA_UPDATE = "metadata_update"
    METRICS_REPORT = "metrics_report"
    PATHS_CHECK = "paths_check"
    PROTECTION_CHECK = "protection_check"
    QUARANTINE_VALIDATE = "quarantine_validate"
    RAT_CHECK = "rat_check"
    RELEASE_FINALISE = "release_finalise"
    SBOM_AUGMENT = "sbom_augment"
    SBOM_CONVERT = "sbom_convert"
    SBOM_GENERATE = "sbom_generate"
    SBOM_GENERATE_CYCLONEDX = "sbom_generate_cyclonedx"
    SBOM_HEATMAP = "sbom_heatmap"
    SBOM_OSV_SCAN = "sbom_osv_scan"
    SBOM_QS_SCORE = "sbom_qs_score"
    SBOM_REVIEW = "sbom_review"
    SBOM_TOOL_SCORE = "sbom_tool_score"
    SIGNATURE_CHECK = "signature_check"
    SVN_IMPORT_FILES = "svn_import_files"
    SVN_PUBLISH = "svn_publish"
    SVN_UNPUBLISH = "svn_unpublish"
    SYNC_KEYS_FROM_SVN = "sync_keys_from_svn"
    TARGZ_INTEGRITY = "targz_integrity"
    TARGZ_STRUCTURE = "targz_structure"
    VOTE_AUTO_RESOLVE = "vote_auto_resolve"
    VOTE_END_NOTIFY = "vote_end_notify"
    VOTE_INITIATE = "vote_initiate"
    WORKFLOW_STATUS = "workflow_status"
    ZIPFORMAT_INTEGRITY = "zipformat_integrity"
    ZIPFORMAT_STRUCTURE = "zipformat_structure"

    @property
    def label(self) -> str:  # noqa: C901
        match self:
            case TaskType.ANNOUNCE_WHEN_READY:
                return "Queued announcement"
            case TaskType.ARCHIVE_COMPARISON:
                return "Archive comparison"
            case TaskType.AUDIT_SEAL:
                return "Audit log sealing"
            case TaskType.CAP_APPROVAL_RESOLVE:
                return "CAP approval resolution"
            case TaskType.CATALOG_SITE_GENERATE:
                return "Catalog site generation"
            case TaskType.COMPARE_SOURCE_TREES:
                return "Compare source trees"
            case TaskType.DISTRIBUTION_STATUS:
                return "Distribution status"
            case TaskType.DISTRIBUTION_WORKFLOW:
                return "Distribution workflow"
            case TaskType.DIST_CHECK:
                return "Dist release check"
            case TaskType.DOWNLOADS_CHECK:
                return "Download availability"
            case TaskType.EXCLUSIONS_CHECK:
                return "License check exclusions"
            case TaskType.GATE_DECISION:
                return "Gate decision"
            case TaskType.HAS_SBOM:
                return "SBOM check"
            case TaskType.HASHING_CHECK:
                return "Hashing check"
            case TaskType.INTEGRITY_CHECK:
                return "Integrity check"
            case TaskType.KEYSERVER_CHECK:
                return "Keyserver check"
            case TaskType.KEYSERVER_UPLOAD:
                return "Keyserver upload"
            case TaskType.KEYS_IMPORT_FILE:
                return "Key import"
            case TaskType.LICENSE_FILES:
                return "License files"
            case TaskType.LICENSE_HEADERS:
                return "License headers"
            case TaskType.LICENSE_THIRD_PARTY:
                return "Third-party licenses"
            case TaskType.MAINTENANCE:
                return "Maintenance"
            case TaskType.MESSAGE_SEND:
                return "Email send"
            case TaskType.METADATA_UPDATE:
                return "Metadata update"
            case TaskType.METRICS_REPORT:
                return "Metrics report"
            case TaskType.PATHS_CHECK:
                return "Paths check"
            case TaskType.PROTECTION_CHECK:
                return "Protection check"
            case TaskType.QUARANTINE_VALIDATE:
                return "Quarantine validation"
            case TaskType.RAT_CHECK:
                return "RAT check"
            case TaskType.RELEASE_FINALISE:
                return "Release finalisation"
            case TaskType.SBOM_AUGMENT:
                return "SBOM augmentation"
            case TaskType.SBOM_CONVERT:
                return "SBOM conversion"
            case TaskType.SBOM_GENERATE:
                return "SBOM generation and augmentation"
            case TaskType.SBOM_GENERATE_CYCLONEDX:
                return "SBOM generation"
            case TaskType.SBOM_HEATMAP:
                return "SBOM heatmap analysis"
            case TaskType.SBOM_OSV_SCAN:
                return "SBOM vulnerability scan"
            case TaskType.SBOM_QS_SCORE:
                return "SBOM QS score"
            case TaskType.SBOM_REVIEW:
                return "SBOM review"
            case TaskType.SBOM_TOOL_SCORE:
                return "SBOM tool score"
            case TaskType.SIGNATURE_CHECK:
                return "Signature check"
            case TaskType.SVN_IMPORT_FILES:
                return "SVN import"
            case TaskType.SVN_PUBLISH:
                return "SVN publish"
            case TaskType.SVN_UNPUBLISH:
                return "SVN unpublish"
            case TaskType.SYNC_KEYS_FROM_SVN:
                return "Sync keys from SVN"
            case TaskType.TARGZ_INTEGRITY:
                return "Targz integrity"
            case TaskType.TARGZ_STRUCTURE:
                return "Targz structure"
            case TaskType.VOTE_AUTO_RESOLVE:
                return "Vote auto-resolution"
            case TaskType.VOTE_END_NOTIFY:
                return "Vote end notification"
            case TaskType.VOTE_INITIATE:
                return "Vote initiation"
            case TaskType.WORKFLOW_STATUS:
                return "Workflow status"
            case TaskType.ZIPFORMAT_INTEGRITY:
                return "Zipformat integrity"
            case TaskType.ZIPFORMAT_STRUCTURE:
                return "Zipformat structure"
            case _:
                assert_never(self)


class UserRole(enum.StrEnum):
    COMMITTEE_MEMBER = "committee_member"
    RELEASE_MANAGER = "release_manager"
    COMMITTER = "committer"
    VISITOR = "visitor"
    ASF_MEMBER = "asf_member"
    SYSADMIN = "sysadmin"


class VersionMethod(enum.StrEnum):
    SIMPLE = "simple"
    SEMVER = "semver"
    CALVER = "calver"


class VoteMode(enum.StrEnum):
    EMAIL = "email"
    TRUSTED = "trusted"


class VoteChoice(enum.StrEnum):
    YES = "+1"
    ABSTAIN = "0"
    NO = "-1"


class RecipientAction(enum.StrEnum):
    # Keys under ReleasePolicy.recipient_defaults
    VOTE = "vote"
    ANNOUNCE = "announce"
    # The result replies to the vote thread, so only its cc and bcc are used
    VOTE_RESULT = "vote_result"


class LifecycleEventType(enum.StrEnum):
    RELEASE = "release"
    ARCHIVE = "archive"
    WITHDRAW = "withdraw"
    EOD = "eod"
    EOS = "eos"
    EOL = "eol"


class ArchiveSource(enum.StrEnum):
    MANUAL = "manual"
    CAP = "cap"
    AUTO_PRIOR = "auto_prior"
    DIST_WATCHER = "dist_watcher"
    CATALOG_ADMIN = "catalog_admin"


# Pydantic models


class QuarantineFileEntryV1(schema.Strict):
    version: Literal[1] = 1
    rel_path: str
    size_bytes: int
    content_hash: str
    errors: list[str] = schema.factory(list)


class ColourBlindnessMode(enum.StrEnum):
    NONE = "None"
    DEUTERANOPIA = "Deuteranopia"
    PROTANOPIA = "Protanopia"
    TRITANOPIA = "Tritanopia"


class UserPreferencesEntry(schema.Subset):
    colour_blindness_mode: ColourBlindnessMode = ColourBlindnessMode.NONE
    nav_pinned: bool = True


# Type decorators
# TODO: Possibly move these to a separate module
# That way, we can more easily track Alembic's dependence on them


class UTCDateTime(sqlalchemy.types.TypeDecorator):
    """
    A custom column type to store datetime in sqlite.

    As sqlite does not have timezone support, we ensure that all datetimes stored
    within sqlite are converted to UTC. When retrieved, the datetimes are constructed
    as offset-aware datetime with UTC as their timezone.
    """

    impl = sqlalchemy.types.TIMESTAMP(timezone=True)

    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value:
            if not isinstance(value, datetime.datetime):
                raise ValueError(f"Unexpected value type {type(value)}")

            if value.tzinfo is None:
                raise ValueError("Unexpected offset-naive datetime")

            # store the datetime in UTC in sqlite as it does not support timezones
            return value.astimezone(datetime.UTC)
        else:
            return value

    def process_result_value(self, value, dialect):
        if isinstance(value, datetime.datetime):
            return value.replace(tzinfo=datetime.UTC)
        else:
            return value


class SafeJSON(sqlalchemy.types.TypeDecorator):
    """JSON column that serialises SafeType and StatePath values.

    Use instead of sqlalchemy.JSON whenever the stored value may contain
    atr.models.safe.SafeType instances (which are not JSON-serialisable by
    the standard library encoder) or atr.models.safe.StatePath instances
    (which include a managed root that must survive the round-trip).
    """

    impl = sqlalchemy.JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        return _safe_json_encode(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return _safe_json_decode(value)


def _safe_json_encode(value: Any) -> Any:
    """Recursively convert SafeType/StatePath instances to JSON-serialisable form."""
    from . import safe

    if isinstance(value, safe.StatePath):
        return {"__type__": "StatePath", "path": str(value.path), "root": str(value.root)}
    if isinstance(value, safe.SafeType):
        return str(value)
    if isinstance(value, dict):
        for k in value:
            if not isinstance(k, str):
                raise TypeError(f"Dict key must be str, got {type(k).__name__!r}: {k!r}")
        return {k: _safe_json_encode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe_json_encode(v) for v in value]
    return value


def _safe_json_decode(value: Any) -> Any:
    """
    Reconstruct StatePath instances from tagged dicts produced by _safe_json_encode.
    Other types are handled cleanly by Pydantic so just return the value
    """
    import pathlib

    from . import safe

    if isinstance(value, dict):
        if value.get("__type__") == "StatePath":
            return safe.StatePath(pathlib.Path(value["path"]), pathlib.Path(value["root"]))
        return {k: _safe_json_decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe_json_decode(v) for v in value]
    return value


class ResultsJSON(sqlalchemy.types.TypeDecorator):
    impl = sqlalchemy.JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        if isinstance(value, dict):
            return value
        raise ValueError("Unsupported value for Results column")

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        try:
            return results.ResultsAdapter.validate_python(value)
        except pydantic.ValidationError:
            # TODO: Should we make this more strict?
            return None


_QUARANTINE_FILE_METADATA_ADAPTER: Final = pydantic.TypeAdapter(list[QuarantineFileEntryV1])


class QuarantineFileMetadataJSON(sqlalchemy.types.TypeDecorator):
    impl = sqlalchemy.JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return _QUARANTINE_FILE_METADATA_ADAPTER.dump_python(value, mode="json")

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return _QUARANTINE_FILE_METADATA_ADAPTER.validate_python(value)


_USER_PREFERENCES_ADAPTER: Final = pydantic.TypeAdapter(UserPreferencesEntry)


class UserPreferencesJSON(sqlalchemy.types.TypeDecorator):
    impl = sqlalchemy.JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, dict):
            return value
        return _USER_PREFERENCES_ADAPTER.dump_python(value, mode="json")

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return _USER_PREFERENCES_ADAPTER.validate_python(value)


# SQL models


def _enum_values(enum_class: type[enum.Enum]) -> list[str]:
    return [member.value for member in enum_class]


def example(value: Any) -> dict[Literal["schema_extra"], dict[str, Any]]:
    return {"schema_extra": {"json_schema_extra": {"examples": [value]}}}


# SQL models with no dependencies


# ApprovalRequest:
class ApprovalRequest(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)
    project_key: str | None = sqlmodel.Field(default=None)
    committee_key: str = sqlmodel.Field()
    action: ApprovalAction = sqlmodel.Field()
    cap_question_id: int | None = sqlmodel.Field(default=None, unique=True)
    status: ApprovalStatus = sqlmodel.Field(default=ApprovalStatus.PENDING, index=True)
    outcome: str | None = None
    requested_by: str = sqlmodel.Field()
    requested_at: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )
    closes_at: datetime.datetime = sqlmodel.Field(sa_column=sqlalchemy.Column(UTCDateTime, nullable=False))
    resolved_at: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))
    permalink: str | None = None
    error: str | None = None

    __table_args__ = (
        sqlalchemy.Index(
            "ix_approvalrequest_active_project",
            "project_key",
            unique=True,
            sqlite_where=sqlalchemy.text("status IN ('PENDING', 'APPROVED')"),
        ),
    )


# Banner:
class Banner(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)
    markdown: str = sqlmodel.Field()
    asf_uid: str = sqlmodel.Field()
    set_at: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )
    level: BannerLevel = sqlmodel.Field(
        default=BannerLevel.INFO, sa_column_kwargs={"server_default": BannerLevel.INFO.name}
    )


# DistHeldRelease: Committee
class DistHeldRelease(sqlmodel.SQLModel, table=True):
    # A release the dist watcher saw published and couldn't place in a project, kept until a
    # person says where it belongs. It holds what the watcher read from the commits that published
    # it, which is all that cataloguing it later needs. The row goes once the release is catalogued
    id: int | None = sqlmodel.Field(default=None, primary_key=True)
    # Where it was published, as the watcher reads it: the top-level dist directory, or a
    # podling's own under the Incubator
    area: str = sqlmodel.Field()
    # The committee asked to say where it belongs, which starts as the area's own. Null leaves it
    # to the admins: no committee has that key, or the committee said it isn't theirs
    committee_key: str | None = sqlmodel.Field(default=None, foreign_key="committee.key")
    # The product name the path gave; null for a release of the area's main product
    subproject: str | None = sqlmodel.Field(default=None)
    # The version as dist writes it
    version: str = sqlmodel.Field()
    # The release's files as paths under the release root
    files: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    # The commit that put each file there, by path, as {"revision": 123, "committer": "uid"}. Per
    # file, since files can join from later commits
    commits: dict[str, dict[str, int | str]] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    # When the commit that published it was made
    released: datetime.datetime = sqlmodel.Field(sa_column=sqlalchemy.Column(UTCDateTime, nullable=False))
    # When it left dist, by the rule that archives a catalogued release; null while it is on
    # dist. A release that has left keeps waiting, and is filed as an archived one
    archived: datetime.datetime | None = sqlmodel.Field(
        default=None, sa_column=sqlalchemy.Column(UTCDateTime, nullable=True)
    )
    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )


# ClientLogin:
class ClientLogin(sqlmodel.SQLModel, table=True):
    # A sign in by the command line client that its user has approved in the browser, and that the
    # client has not yet exchanged for a PAT. The row is deleted by the exchange, so a code works once
    # The SHA3-256 of the one-time code that the browser carries to the client, never the code itself
    code_hash: str = sqlmodel.Field(primary_key=True, **example("0123456789abcdef"))
    asf_uid: str = sqlmodel.Field(index=True)
    # The PKCE S256 challenge that the client sent when it started the sign in
    # Only the client holds the verifier, and the exchange has to present it
    challenge: str = sqlmodel.Field()
    # Unix times. A row that was never exchanged is pruned once it has expired
    created: int = sqlmodel.Field()
    expires: int = sqlmodel.Field(index=True)


# DistRule:
class DistRule(sqlmodel.SQLModel, table=True):
    # One tunable the dist watcher's decomposer reads. The kind says how to read the row;
    # committee scopes project remaps and committee buckets, and the remaining columns carry
    # whatever that kind needs - a bare token in pattern for the membership sets, or a
    # committee/subproject match remapped to target for a project remap
    id: int | None = sqlmodel.Field(default=None, primary_key=True)
    kind: DistRuleKind = sqlmodel.Field(
        sa_column=sqlalchemy.Column(sqlalchemy.Enum(DistRuleKind, values_callable=_enum_values), nullable=False)
    )
    # The match committee for project remaps and committee buckets; unused by the other kinds
    committee: str | None = sqlmodel.Field(default=None)
    # The remap's match subproject; null matches a committee-level dist layout
    subproject: str | None = sqlmodel.Field(default=None)
    # The matched token or directory name - the value the membership-set kinds test against
    pattern: str | None = sqlmodel.Field(default=None)
    # The remap's output project key; only a project remap uses it
    target: str | None = sqlmodel.Field(default=None)
    # Off keeps a row in the table and out of the loaded rule set, so a quirk can be
    # parked without losing the note that explains it
    enabled: bool = sqlmodel.Field(default=True)
    # Why the rule exists - the reasoning that used to sit in an inline comment
    note: str | None = sqlmodel.Field(default=None)

    __table_args__ = (sqlalchemy.Index("ix_distrule_kind", "kind"),)


# GateConfig:
class GateConfig(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)
    repository_id: int = sqlmodel.Field()
    repository: str = sqlmodel.Field()
    committee_key: str = sqlmodel.Field()
    environment: str = sqlmodel.Field()
    workflow: str = sqlmodel.Field()
    event: str = sqlmodel.Field()
    ref_type: str = sqlmodel.Field()
    ref_pattern: str = sqlmodel.Field()
    notify: str = sqlmodel.Field(default="")
    previous_id: int | None = sqlmodel.Field(default=None)
    status: GateStatus = sqlmodel.Field(default=GateStatus.PENDING)
    decisions: dict[str, bool] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    decided: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))


# GateRequest:
class GateRequest(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)
    repository_id: int = sqlmodel.Field()
    run_id: int | None = sqlmodel.Field(default=None)
    run_attempt: int | None = sqlmodel.Field(default=None)
    head_sha: str = sqlmodel.Field()
    ref: str = sqlmodel.Field()
    actor: str = sqlmodel.Field()
    actor_asf_uid: str | None = sqlmodel.Field(default=None)
    status: GateStatus = sqlmodel.Field(default=GateStatus.PENDING)
    decisions: dict[str, bool] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    decided: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))

    __table_args__ = (sqlalchemy.Index("ix_gaterequest_run", "repository_id", "run_id", "run_attempt", unique=True),)


# KeyAttestable:
class KeyAttestable(sqlmodel.SQLModel, table=True):
    fingerprint: str = sqlmodel.Field(primary_key=True)
    seq: int = sqlmodel.Field(primary_key=True)
    operation: KeyOperation = sqlmodel.Field(
        sa_column=sqlalchemy.Column(sqlalchemy.Enum(KeyOperation, values_callable=_enum_values), nullable=False)
    )
    source: str = sqlmodel.Field()
    input: bytes | None = sqlmodel.Field(default=None)
    deletions: bytes | None = sqlmodel.Field(default=None)
    additions: bytes | None = sqlmodel.Field(default=None)
    updated: datetime.datetime = sqlmodel.Field(sa_column=sqlalchemy.Column(UTCDateTime, nullable=False))
    actor: str = sqlmodel.Field()
    role: KeyRole = sqlmodel.Field(
        sa_column=sqlalchemy.Column(sqlalchemy.Enum(KeyRole, values_callable=_enum_values), nullable=False)
    )


# KeyLink:
class KeyLink(sqlmodel.SQLModel, table=True):
    committee_key: str = sqlmodel.Field(foreign_key="committee.key", primary_key=True, ondelete="CASCADE")
    # Authorisation is granted to the certificate as a whole, never to an individual signing key
    key_fingerprint: str = sqlmodel.Field(foreign_key="signingcertificate.fingerprint", primary_key=True)
    # Set when a REFLECT-mode sync found this certificate gone from the committee's SVN KEYS file
    # but couldn't drop it because the key had signed artifacts. It stays linked and flagged so the
    # PMC can see the mismatch; cleared once the key reappears in SVN or someone resolves it by hand.
    svn_removed_flagged: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
    )


# MailingList:
class MailingList(sqlmodel.SQLModel, table=True):
    # A public mailing list, as lists.apache.org reports it, such as dev at tomcat.apache.org.
    # Private lists aren't reported
    domain: str = sqlmodel.Field(primary_key=True, **example("tomcat.apache.org"))
    label: str = sqlmodel.Field(primary_key=True, **example("dev"))


# Notification:
class Notification(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)
    asf_uid: str = sqlmodel.Field()
    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )
    level: NotificationLevel = sqlmodel.Field(default=NotificationLevel.ERROR)
    message: str = sqlmodel.Field()
    # An ATR path the notification acts on, built by the sender and never by a user
    link: str | None = sqlmodel.Field(default=None)
    link_text: str | None = sqlmodel.Field(default=None)
    dedup_hash: str = sqlmodel.Field()
    is_admin: bool = sqlmodel.Field(default=False)

    __table_args__ = (
        sqlalchemy.Index("ix_notification_asf_uid_created", "asf_uid", "created"),
        sqlalchemy.Index("ix_notification_asf_uid_dedup_hash", "asf_uid", "dedup_hash", unique=True),
    )


# PersonalAccessToken:
class PersonalAccessToken(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)
    # asfuid is the authentication subject (null for a system PAT, which has no
    # owning user). created_by is always set, so we can still revoke all
    # tokens a given admin minted even when asfuid is null.
    asfuid: str | None = sqlmodel.Field(default=None, index=True)
    created_by: str = sqlmodel.Field(index=True)
    token_hash: str = sqlmodel.Field(unique=True)
    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )
    expires: datetime.datetime = sqlmodel.Field(sa_column=sqlalchemy.Column(UTCDateTime, nullable=False))
    last_used: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))
    expiry_reminder_days: int | None = None
    label: str | None = None
    # System tokens are admin-minted for service callers (e.g. the .asf.yaml
    # processor). The JWTs they mint carry the fixed system identity, skip
    # the LDAP check, and gain system privileges.
    is_system: bool = sqlmodel.Field(default=False)
    # Optional comma separated list of IPs or CIDRs the token may be exchanged
    # from. Null means no restriction.
    allowed_ip: str | None = None

    @property
    def is_expired(self) -> bool:
        return self.expires < datetime.datetime.now(datetime.UTC)

    def allows_ip(self, client_ip: str | None) -> bool:
        if self.allowed_ip is None:
            return True
        if client_ip is None:
            return False
        try:
            address = ipaddress.ip_address(client_ip)
            # Mixed address families compare as not contained rather than
            # raising, so a v4 client against a v6 network is simply denied
            return any(address in network for network in self.parse_allowed_ips(self.allowed_ip))
        except ValueError:
            return False

    @staticmethod
    def parse_allowed_ips(value: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        # A bare address is accepted as its own single host network. Any
        # entry that fails to parse raises ValueError for the caller to handle
        parts = [part.strip() for part in value.split(",")]
        return [ipaddress.ip_network(part, strict=False) for part in parts if part]


# PubSubFailure:
class PubSubFailure(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)
    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )
    cursor: str | None = sqlmodel.Field(default=None)
    detail: str = sqlmodel.Field()
    payload: dict[str, Any] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )


# RevisionCounter:
class RevisionCounter(sqlmodel.SQLModel, table=True):
    release_key: str = sqlmodel.Field(primary_key=True)
    last_allocated_number: int = sqlmodel.Field(default=0)


# VoteCounter:
class VoteCounter(sqlmodel.SQLModel, table=True):
    release_key: str = sqlmodel.Field(primary_key=True)
    last_allocated_number: int = sqlmodel.Field(default=0)


# SSHKey:
class SSHKey(sqlmodel.SQLModel, table=True):
    fingerprint: str = sqlmodel.Field(primary_key=True)
    key: str
    asf_uid: str


# Task:
class Task(sqlmodel.SQLModel, table=True):
    """A task in the task queue."""

    id: int = sqlmodel.Field(default=None, primary_key=True)
    status: TaskStatus = sqlmodel.Field(default=TaskStatus.QUEUED, index=True)
    task_type: TaskType
    task_args: Any = sqlmodel.Field(sa_column=sqlalchemy.Column(SafeJSON))
    inputs_hash: str | None = sqlmodel.Field(
        default=None,
        **example("blake3:7f83b1657ff1fc..."),
        unique=True,
        index=True,
    )
    asf_uid: str
    added: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, index=True, nullable=False),
    )
    scheduled: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime, index=True),
    )
    started: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
    )
    pid: int | None = None
    pid_created: float | None = None
    completed: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
    )
    result: results.Results | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(ResultsJSON))
    error: str | None = None

    workflow: "WorkflowStatus" = sqlmodel.Relationship(back_populates="task")

    # Used for check tasks
    # We don't put these in task_args because we want to query them efficiently
    project_key: str | None = sqlmodel.Field(default=None, foreign_key="project.key")
    version_key: str | None = sqlmodel.Field(default=None, index=True)
    revision_number: str | None = sqlmodel.Field(default=None, index=True)
    primary_rel_path: str | None = sqlmodel.Field(default=None, index=True)

    @pydantic.field_serializer("task_args", when_used="json")
    def serialise_task_args(self, value: Any) -> Any:
        # The args can hold safe-typed values, which Pydantic can't encode alone
        return _safe_json_encode(value)

    def model_post_init(self, _context):
        if isinstance(self.task_type, str):
            self.task_type = TaskType(self.task_type)

        if isinstance(self.status, str):
            self.status = TaskStatus(self.status)

        if isinstance(self.added, str):
            self.added = datetime.datetime.fromisoformat(self.added)

        if isinstance(self.started, str):
            self.started = datetime.datetime.fromisoformat(self.started)

        if isinstance(self.completed, str):
            self.completed = datetime.datetime.fromisoformat(self.completed)

        if isinstance(self.result, dict):
            self.result = results.ResultsAdapter.validate_python(self.result)

    @property
    def safe_primary_rel_path(self) -> safe.RelPath | None:
        """Get the typesafe validated relative path for the task, if set."""
        return safe.RelPath(self.primary_rel_path) if self.primary_rel_path else None

    # Create an index on status and added for efficient task claiming
    __table_args__ = (
        sqlalchemy.Index("ix_task_status_added", "status", "added"),
        # Ensure valid status transitions:
        # - QUEUED can transition to ACTIVE
        # - ACTIVE can transition to COMPLETED, FAILED, or BROKEN
        # - COMPLETED, FAILED, and BROKEN are terminal states
        sqlalchemy.CheckConstraint(
            """
            (
                -- Initial state is always valid
                status = 'QUEUED'
                -- QUEUED -> ACTIVE requires setting started time and pid
                OR (status = 'ACTIVE' AND started IS NOT NULL AND pid IS NOT NULL)
                -- ACTIVE -> COMPLETED requires setting completed time and result
                OR (status = 'COMPLETED' AND completed IS NOT NULL AND result IS NOT NULL)
                -- ACTIVE -> FAILED requires setting completed time and error (result optional)
                OR (status = 'FAILED' AND completed IS NOT NULL AND error IS NOT NULL)
                -- ACTIVE -> BROKEN requires setting completed time and error (result optional)
                OR (status = 'BROKEN' AND completed IS NOT NULL AND error IS NOT NULL)
            )
            """,
            name="valid_task_status_transitions",
        ),
    )


# TextValue:
class TextValue(sqlmodel.SQLModel, table=True):
    # Composite primary key, automatically handled by SQLModel
    ns: str = sqlmodel.Field(primary_key=True, index=True)
    key: str = sqlmodel.Field(primary_key=True, index=True)
    value: str = sqlmodel.Field()


# UserSession:
class UserSession(sqlmodel.SQLModel, table=True):
    sid_hash: str = sqlmodel.Field(default="", primary_key=True)
    uid: str = sqlmodel.Field(index=True)
    dn: str | None = sqlmodel.Field(default=None)
    fullname: str | None = sqlmodel.Field(default=None)
    email: str | None = sqlmodel.Field(default=None)
    is_member: bool = sqlmodel.Field(default=False)
    is_chair: bool = sqlmodel.Field(default=False)
    is_root: bool = sqlmodel.Field(default=False)
    member_committees: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    participant_committees: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    mfa: bool = sqlmodel.Field(default=False)
    is_role: bool = sqlmodel.Field(default=False)
    ip_address: str | None = sqlmodel.Field(default=None, nullable=True)
    admin_uid: str | None = sqlmodel.Field(default=None, index=True)
    last_account_check: float | None = sqlmodel.Field(default=None)
    downgrade_admin_to_user: bool = sqlmodel.Field(default=False)
    cts: float = sqlmodel.Field(default=0.0, nullable=False)
    uts: float = sqlmodel.Field(default=0.0, nullable=False)

    @property
    def committees(self) -> list[str]:
        """The committees the user is a member of, under the name asfquart's SessionProtocol reads."""
        return self.member_committees

    def model_post_init(self, _context: Any) -> None:
        if (self.email is None) and self.uid:
            self.email = f"{self.uid}@apache.org"


# SessionFormError:
class SessionFormError(sqlmodel.SQLModel, table=True):
    sid_hash: str = sqlmodel.Field(default="", primary_key=True, foreign_key="usersession.sid_hash", ondelete="CASCADE")
    path: str = sqlmodel.Field(default="", primary_key=True)
    payload: dict[str, Any] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    cts: float = sqlmodel.Field(default=0.0, nullable=False)


# SignatureHint:
class SignatureHint(sqlmodel.SQLModel, table=True):
    hint: str = sqlmodel.Field(primary_key=True, **example("0123456789abcdef"))


# WorkflowJti:
class WorkflowJti(sqlmodel.SQLModel, table=True):
    # The jti of a GitHub OIDC token that has already minted a workflow SSH key
    jti: str = sqlmodel.Field(primary_key=True, **example("0123456789abcdef"))
    # Unix time, taken from the token's own exp so that rows can be pruned once it can't be replayed
    expires: int = sqlmodel.Field(index=True)
    consumed: int = sqlmodel.Field()


# WorkflowJwt:
class WorkflowJwt(sqlmodel.SQLModel, table=True):
    # The jti of a project JWT that ATR issued in exchange for a GitHub OIDC token
    jti: str = sqlmodel.Field(primary_key=True, **example("0123456789abcdef"))
    project_key: str = sqlmodel.Field(index=True)
    asf_uid: str = sqlmodel.Field(index=True)
    github_uid: str = sqlmodel.Field()
    github_nid: int = sqlmodel.Field()
    github_payload: dict[str, Any] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    # Declared by the workflow rather than signed by GitHub, so kept out of github_payload
    source_commit: str | None = sqlmodel.Field(default=None)
    # Whether the archives this token uploads are taken to come from the workflow's own repository
    declare_sources: bool = sqlmodel.Field(default=True)
    expires: int = sqlmodel.Field(index=True)
    revoked: bool = sqlmodel.Field(default=False)


# WorkflowSSHKey:
class WorkflowSSHKey(sqlmodel.SQLModel, table=True):
    fingerprint: str = sqlmodel.Field(primary_key=True, index=True)
    key: str = sqlmodel.Field()
    project_key: str = sqlmodel.Field(index=True)
    asf_uid: str = sqlmodel.Field(index=True)
    github_uid: str = sqlmodel.Field(index=True)
    github_nid: int = sqlmodel.Field(index=True)
    github_payload: dict[str, Any] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    # Declared by the workflow rather than signed by GitHub, so kept out of github_payload
    source_commit: str | None = sqlmodel.Field(default=None)
    # Whether the archives this key uploads are taken to come from the workflow's own repository
    declare_sources: bool = sqlmodel.Field(default=True)
    expires: int = sqlmodel.Field()
    revoked: bool = sqlmodel.Field(default=False)


# SQL core models


# Committee: Committee Project SigningCertificate
class Committee(sqlmodel.SQLModel, table=True):
    key: str = sqlmodel.Field(unique=True, primary_key=True, **example("example"))
    name: str | None = sqlmodel.Field(default=None, **example("Example"))
    charter: str | None = sqlmodel.Field(default=None, **example("Example"))
    # True only if this is an incubator podling with a PPMC
    is_podling: bool = sqlmodel.Field(default=False)
    keys_mode: KeysMode = sqlmodel.Field(default=KeysMode.REFLECT)
    vote_mode: VoteMode | None = sqlmodel.Field(default=None)
    automatic_vote_resolution: bool | None = sqlmodel.Field(default=None, exclude=True)
    # The committee's public lists that a release can be announced on: its dev, user, announce
    # and general lists. The metadata update keeps them current
    mail_addresses: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )

    # The date the PMC itself retired, not the dates its projects did. Null when there's
    # no such date, which includes a committee that's retired but undated (an older Attic
    # entry we have no record for); is_archived carries the status
    archived: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
        **example(datetime.datetime(2026, 1, 15, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    # The archived status. The archived date above can be null while this is true,
    # for a committee we know has retired but can't date
    is_archived: bool = sqlmodel.Field(default=False)
    # True once the PMC has been through the projects and releases we seeded for them.
    # Until then the catalogue says as much, because nobody who would know has checked it
    catalog_reviewed: bool = sqlmodel.Field(default=False)
    # The domain the committee's mailing lists are on, as Whimsy gives it. Most are on
    # <key>.apache.org, but some aren't, such as httpcomponents on hc.apache.org
    mail_domain: str | None = sqlmodel.Field(default=None, **example("hc.apache.org"))
    # True when the PMC allows GitHub Actions workflows in its projects' repositories to upload
    # to drafts. Uploads also need an automated release signing key, so this alone isn't enough.
    # Kept out of serialised output, as the API returns whole committee rows
    github_oidc_enabled: bool = sqlmodel.Field(default=False, exclude=True)

    # 1-M: Committee -> [Committee]
    # M-1: Committee -> Committee
    child_committees: list["Committee"] = sqlmodel.Relationship(
        sa_relationship_kwargs=dict(
            backref=orm.backref("parent_committee", remote_side="Committee.key"),
        ),
    )

    # M-1: Committee -> Committee
    # 1-M: Committee -> [Committee]
    parent_committee_key: str | None = sqlmodel.Field(default=None, foreign_key="committee.key")
    # parent_committee: Optional["Committee"]

    # 1-M: Committee -> [Project]
    # M-1: Project -> Committee
    projects: list["Project"] = sqlmodel.Relationship(back_populates="committee")

    committee_members: list[str] = sqlmodel.Field(
        default_factory=list,
        sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False),
        **example(["sbp", "arm", "wave"]),
    )
    committers: list[str] = sqlmodel.Field(
        default_factory=list,
        sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False),
        **example(["sbp", "arm", "wave"]),
    )
    release_managers: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False), **example(["wave"])
    )

    # M-M: Committee -> [SigningCertificate]
    # M-M: SigningCertificate -> [Committee]
    signing_certificates: list["SigningCertificate"] = sqlmodel.Relationship(
        back_populates="committees",
        link_model=KeyLink,
        sa_relationship_kwargs={
            "secondaryjoin": "and_(SigningCertificate.fingerprint == KeyLink.key_fingerprint,"
            " SigningCertificate.deleted.is_(None))",
        },
    )

    updated: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))
    updated_by: str | None = sqlmodel.Field(default=None)
    update_type: UpdateType = sqlmodel.Field(default=UpdateType.MANUAL, **example(UpdateType.MANUAL))

    @property
    def list_domain(self) -> str:
        """The domain the committee's mailing lists are on."""
        return self.mail_domain or f"{self.key}.apache.org"

    @property
    def display_name(self) -> str:
        """Get the display name for the committee."""
        name = self.name or self.key.title()
        return f"{name} (Incubating)" if self.is_podling else name

    @property
    def effective_automatic_vote_resolution(self) -> bool:
        return (self.effective_vote_mode == VoteMode.TRUSTED) and (self.automatic_vote_resolution is True)

    @property
    def effective_vote_mode(self) -> VoteMode:
        return self.vote_mode or VoteMode.EMAIL

    @property
    def in_attic(self) -> bool:
        """Whether the committee's projects are in the Attic: it was dissolved, or it is the Attic."""
        return (self.is_archived and (not self.is_podling)) or (self.key == "attic")

    def mark_updated(self, *, by: str, update_type: UpdateType) -> None:
        self.updated = datetime.datetime.now(datetime.UTC)
        self.updated_by = by
        self.update_type = update_type


def see_also(arg: Any) -> None:
    pass


class PolicySettings:
    """Release settings as they are read: the values on a release policy, with a default for each one left unset.

    A class with a release policy and a committee reads its settings through these. Project is one,
    and so is the settings object for one cycle of a project.
    """

    if TYPE_CHECKING:
        committee: "Committee | None"
        release_policy: "ReleasePolicy | None"

    @property
    def policy_announce_release_default(self) -> str:
        template = """\
The Apache {{COMMITTEE}} project team is pleased to announce the
release of {{PROJECT_NAME}} {{VERSION}}.

This is a stable release available for production use.

Downloads are available from the following URL:

{{DOWNLOAD_URL}}
{{PODLING_DISCLAIMER}}
On behalf of the Apache {{COMMITTEE}} project team,

{{YOUR_FULL_NAME}} ({{YOUR_ASF_ID}})
"""
        if self.committee and self.committee.is_podling:
            return template
        return template.replace("{{PODLING_DISCLAIMER}}\n", "\n")

    @property
    def policy_announce_release_subject_default(self) -> str:
        return "[ANNOUNCE] {{PROJECT_NAME}} {{VERSION}} released"

    @property
    def policy_start_vote_default(self) -> str:
        return """Hello {{COMMITTEE}},

I'd like to call a vote on releasing the following artifacts as
Apache {{PROJECT_NAME}} {{VERSION}}. This vote is being conducted using
the Apache Trusted Releases (ATR) platform.

The page of the release candidate from ATR revision {{REVISION}},
which includes downloads, can be found at:

  {{REVIEW_URL}}

The file manifest for ATR revision {{REVISION}}, including file digests,
can be found at:

  {{MANIFEST_URL}}

The release artifacts are signed with one or more OpenPGP keys from:

  {{KEYS_FILE}}
{{FIRST_ROUND_THREAD}}
Please review the release candidate and vote accordingly.

[ ] +1 Release this package
[ ] +0 Abstain
[ ] -1 Do not release this package (please provide specific comments)

{{VOTE_INSTRUCTIONS}}

The vote is open for {{DURATION}} hours.

{{RELEASE_CHECKLIST}}
Thanks,
{{YOUR_FULL_NAME}} ({{YOUR_ASF_ID}})
"""

    @property
    def policy_start_vote_subject_default(self) -> str:
        return "[VOTE] Release {{PROJECT_NAME}} {{VERSION}}"

    @property
    def policy_finish_vote_subject_default(self) -> str:
        return "[RESULT] [VOTE] Release {{PROJECT_NAME}} {{VERSION}} {{RESOLUTION}}"

    @property
    def policy_finish_vote_default(self) -> str:
        return """Dear {{COMMITTEE}} participants,

The vote on {{PROJECT_NAME}} {{VERSION}} {{OUTCOME}}.

{{ATR_TALLY}}

Thank you for your participation.

Sincerely,
{{YOUR_FULL_NAME}} ({{YOUR_ASF_ID}})
"""

    @property
    def policy_default_min_hours(self) -> int:
        return 72

    @property
    def policy_announce_release_subject(self) -> str:
        if ((policy := self.release_policy) is None) or (policy.announce_release_subject == ""):
            return self.policy_announce_release_subject_default
        return policy.announce_release_subject

    @property
    def policy_announce_release_template_url(self) -> str:
        if (policy := self.release_policy) is None:
            return ""
        return policy.announce_release_template_url

    @property
    def policy_announce_release_template(self) -> str:
        if ((policy := self.release_policy) is None) or (policy.announce_release_template == ""):
            return self.policy_announce_release_default
        return policy.announce_release_template

    def policy_recipients(self, action: RecipientAction) -> tuple[str, list[str], list[str]]:
        # Raw stored defaults for an action; empty when nothing has been set.
        policy = self.release_policy
        entry: dict[str, Any] = {}
        if policy is not None:
            entry = policy.recipient_defaults.get(action.value) or {}
        # Read in lower case, as they are stored now, so an older entry with capitals reads the same
        to = str(entry.get("to") or "").lower()
        cc = [str(address).lower() for address in (entry.get("cc") or [])]
        bcc = [str(address).lower() for address in (entry.get("bcc") or [])]
        return to, cc, bcc

    @property
    def policy_vote_mode(self) -> VoteMode:
        if self.committee is None:
            return VoteMode.EMAIL
        return self.committee.effective_vote_mode

    @property
    def policy_automatic_vote_resolution(self) -> bool:
        if self.committee is None:
            return False
        return self.committee.effective_automatic_vote_resolution

    @property
    def policy_min_hours(self) -> int:
        if ((policy := self.release_policy) is None) or (policy.min_hours is None):
            # TODO: Not sure what the default should be
            return self.policy_default_min_hours
        return policy.min_hours

    @property
    def policy_download_path_suffix(self) -> str:
        if ((policy := self.release_policy) is None) or (policy.download_path_suffix == ""):
            return ""
        return policy.download_path_suffix

    @property
    def policy_release_checklist(self) -> str:
        if ((policy := self.release_policy) is None) or (policy.release_checklist == ""):
            return ""
        return policy.release_checklist

    @property
    def policy_vote_comment_template_url(self) -> str:
        if (policy := self.release_policy) is None:
            return ""
        return policy.vote_comment_template_url

    @property
    def policy_vote_comment_template(self) -> str:
        if ((policy := self.release_policy) is None) or (policy.vote_comment_template == ""):
            return ""
        return policy.vote_comment_template

    @property
    def policy_start_vote_subject(self) -> str:
        if ((policy := self.release_policy) is None) or (policy.start_vote_subject == ""):
            return self.policy_start_vote_subject_default
        return policy.start_vote_subject

    @property
    def policy_start_vote_template_url(self) -> str:
        if (policy := self.release_policy) is None:
            return ""
        return policy.start_vote_template_url

    @property
    def policy_start_vote_template(self) -> str:
        if ((policy := self.release_policy) is None) or (policy.start_vote_template == ""):
            return self.policy_start_vote_default
        return policy.start_vote_template

    @property
    def policy_finish_vote_subject(self) -> str:
        if ((policy := self.release_policy) is None) or (policy.finish_vote_subject == ""):
            return self.policy_finish_vote_subject_default
        return policy.finish_vote_subject

    @property
    def policy_finish_vote_template_url(self) -> str:
        if (policy := self.release_policy) is None:
            return ""
        return policy.finish_vote_template_url

    @property
    def policy_finish_vote_template(self) -> str:
        if ((policy := self.release_policy) is None) or (policy.finish_vote_template == ""):
            return self.policy_finish_vote_default
        return policy.finish_vote_template

    @property
    def policy_binary_artifact_paths(self) -> list[str]:
        if (policy := self.release_policy) is None:
            return []
        # TODO: The type of policy.binary_artifact_paths is list[str]
        # But the production server has None values
        return policy.binary_artifact_paths or []

    @property
    def policy_source_artifact_paths(self) -> list[str]:
        if (policy := self.release_policy) is None:
            return []
        # TODO: The type of policy.source_artifact_paths is list[str]
        # But the production server has None values
        return policy.source_artifact_paths or []

    @property
    def policy_license_check_mode(self) -> LicenseCheckMode:
        if (policy := self.release_policy) is None:
            return LicenseCheckMode.RAT
        return policy.license_check_mode

    @property
    def policy_source_excludes_lightweight(self) -> list[str]:
        if (policy := self.release_policy) is None:
            return []
        return policy.source_excludes_lightweight or []

    @property
    def policy_source_excludes_rat(self) -> list[str]:
        if (policy := self.release_policy) is None:
            return []
        return policy.source_excludes_rat or []

    @property
    def policy_rat_excludes_url(self) -> str:
        if (policy := self.release_policy) is None:
            return ""
        return policy.rat_excludes_url or ""

    @property
    def policy_tagging_spec(self) -> dict[str, Any] | None:
        if (policy := self.release_policy) is None:
            return None
        return policy.file_tag_mappings

    @property
    def policy_github_repository_name(self) -> str:
        if (policy := self.release_policy) is None:
            return ""
        return policy.github_repository_name

    @property
    def policy_file_tag_mappings(self) -> dict[str, Any]:
        if (policy := self.release_policy) is None:
            return {}
        return policy.file_tag_mappings or {}

    @property
    def policy_github_vote_workflow_path(self) -> list[str]:
        if (policy := self.release_policy) is None:
            return []
        return policy.github_vote_workflow_path or []

    @property
    def policy_github_finish_workflow_path(self) -> list[str]:
        if (policy := self.release_policy) is None:
            return []
        return policy.github_finish_workflow_path or []

    @property
    def policy_auto_archive_prior_release(self) -> bool:
        if (policy := self.release_policy) is None:
            return False
        return policy.auto_archive_prior_release

    @property
    def policy_require_version_in_filenames(self) -> bool:
        if (policy := self.release_policy) is None:
            return False
        return policy.require_version_in_filenames


# Project: Project Committee Release DistributionChannel ReleasePolicy
class Project(sqlmodel.SQLModel, PolicySettings, table=True):
    key: str = sqlmodel.Field(primary_key=True, unique=True, **example("example"))
    # TODO: Ideally full_name would be unique for str only, but that's complex
    # We always include "Apache" in the full_name
    name: str | None = sqlmodel.Field(default=None, **example("Apache Example"))

    status: ProjectStatus = sqlmodel.Field(default=ProjectStatus.ACTIVE, **example(ProjectStatus.ACTIVE))

    # M-1: Project -> Project
    # 1-M: (Project.child_project is missing, would be Project -> [Project])
    super_project_key: str | None = sqlmodel.Field(default=None, foreign_key="project.key")
    # NOTE: Neither "Project" | None nor "Project | None" works
    super_project: Optional["Project"] = sqlmodel.Relationship()

    description: str | None = sqlmodel.Field(default=None, **example("Example is a simple example project"))
    categories: str | None = sqlmodel.Field(default=None, **example("data,storage"))
    programming_languages: str | None = sqlmodel.Field(default=None, **example("c,python"))

    short_description: str | None = sqlmodel.Field(default=None, **example("A simple example project"))
    homepage: str | None = sqlmodel.Field(default=None, **example("https://example.apache.org/"))
    lifecycle_page: str | None = sqlmodel.Field(default=None, **example("https://example.apache.org/lifecycle"))
    download_page: str | None = sqlmodel.Field(default=None, **example("https://example.apache.org/download"))
    bug_database: str | None = sqlmodel.Field(default=None, **example("https://issues.apache.org/jira/browse/EXAMPLE"))
    mailing_lists: str | None = sqlmodel.Field(
        default=None, **example("https://example.apache.org/community/mailing-lists")
    )
    repositories: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    standards: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )

    security_contact: str | None = sqlmodel.Field(default=None, **example("security@example.apache.org"))
    threat_model_link: str | None = sqlmodel.Field(
        default=None, **example("https://example.apache.org/security/threat-model")
    )
    threat_model_src_link: str | None = sqlmodel.Field(
        default=None, **example("https://example.apache.org/security/threat-model.md")
    )

    # Version-scheme metadata (#912). For "simple" projects the pattern fields are null
    # and the project keeps a single "default" cycle.
    version_method: VersionMethod = sqlmodel.Field(default=VersionMethod.SIMPLE, **example(VersionMethod.SIMPLE))
    version_pattern: str | None = sqlmodel.Field(default=None, **example(r"^\d+\.\d+\.\d+$"))
    cycle_match: str | None = sqlmodel.Field(default=None, **example(r"^(\d+)\.\d+\.\d+$"))
    calver_format: str | None = sqlmodel.Field(default=None, **example("(YY.MM).N"))
    branch_template: str | None = sqlmodel.Field(default=None, **example("release-{cycle}"))

    # Limits that an admin has set for this project, each null to take the default in atr.quota
    quota_project_bytes: int | None = sqlmodel.Field(default=None, **example(53687091200))
    quota_project_releases: int | None = sqlmodel.Field(default=None, **example(20))
    quota_release_bytes: int | None = sqlmodel.Field(default=None, **example(53687091200))
    quota_release_files: int | None = sqlmodel.Field(default=None, **example(10000))

    # M-1: Project -> Committee
    # 1-M: Committee -> [Project]
    committee_key: str | None = sqlmodel.Field(default=None, foreign_key="committee.key", **example("example"))
    committee: Committee | None = sqlmodel.Relationship(back_populates="projects")
    see_also(Committee.projects)

    # 1-M: Project -> [Release]
    # M-1: Release -> Project
    # see_also(Release.project)
    releases_including_embargoed: list["Release"] = sqlmodel.Relationship(back_populates="project")

    @property
    def releases(self) -> list["Release"]:
        return [release for release in self.releases_including_embargoed if (not release.is_embargoed)]

    # 1-M: Project -C-> [ProjectCycle]
    # M-1: ProjectCycle -> Project
    cycles: list["ProjectCycle"] = sqlmodel.Relationship(
        back_populates="project",
        cascade_delete=True,
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )

    # # 1-M: Project -> [DistributionChannel]
    # # M-1: DistributionChannel -> Project
    # distribution_channels: list["DistributionChannel"] = sqlmodel.Relationship(back_populates="project")

    # 1-1: Project -C-> ReleasePolicy
    # 1-1: ReleasePolicy -> Project
    release_policy_id: int | None = sqlmodel.Field(default=None, foreign_key="releasepolicy.id", ondelete="CASCADE")
    release_policy: Optional["ReleasePolicy"] = sqlmodel.Relationship(
        cascade_delete=True, sa_relationship_kwargs={"cascade": "all, delete-orphan", "single_parent": True}
    )

    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
        **example(datetime.datetime(2025, 5, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    created_by: str | None = sqlmodel.Field(default=None, **example("user"))

    updated: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))
    updated_by: str | None = sqlmodel.Field(default=None)
    update_type: UpdateType = sqlmodel.Field(default=UpdateType.MANUAL, **example(UpdateType.MANUAL))

    @property
    def display_name(self) -> str:
        """Get the display name for the Project."""
        base = self.name or str(self.key)
        if self.committee and self.committee.is_podling:
            return f"{base} (Incubating)"
        return base

    @property
    def updated_by_display(self) -> str:
        """Who or what last updated the project, for display."""
        match self.update_type:
            case UpdateType.BOOTSTRAP:
                return "bootstrap"
            case UpdateType.ASFYAML:
                return ".asf.yaml"
            case UpdateType.ASFYAML_FULL:
                return ".asf.yaml (full)"
            case UpdateType.MANUAL:
                return self.updated_by or "unknown"

    def mark_updated(self, *, by: str, update_type: UpdateType) -> None:
        self.updated = datetime.datetime.now(datetime.UTC)
        self.updated_by = by
        self.update_type = update_type

    @property
    def is_synced_from_asf_yaml(self) -> bool:
        """Whether the project's last update came from .asf.yaml, in either sync mode."""
        return self.update_type in {UpdateType.ASFYAML, UpdateType.ASFYAML_FULL}

    @property
    def is_active(self) -> bool:
        """Whether the project's status is active."""
        return self.status == ProjectStatus.ACTIVE

    @property
    def is_archived(self) -> bool:
        """Whether the project is archived, by its PMC (dormant) or with its PMC (retired)."""
        return self.status in {ProjectStatus.DORMANT, ProjectStatus.RETIRED}

    @property
    def github_repositories(self) -> set[str]:
        # Only the metadata says where the source lives - the policy's repository is where upload workflows run
        return {
            match[1].removesuffix(".git")
            for url in self.repositories
            if (match := re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/?", url))
        }

    @property
    def upload_repositories(self) -> set[str]:
        # The GitHub repositories whose workflows can upload to this project, which have to be
        # under apache/. Lower-cased, as GitHub doesn't tell apache/Foo from apache/foo
        return {name.lower() for name in self.github_repositories if name.lower().startswith("apache/")}

    @property
    def safe_key(self) -> safe.ProjectKey:
        """Get the typesafe validated name for the Project"""
        return safe.ProjectKey(self.key)

    @property
    def short_display_name(self) -> str:
        """Get the short display name for the Project."""
        name = self.display_name
        if name.startswith("Apache Software Foundation "):
            return name.removeprefix("Apache Software Foundation ")
        return name.removeprefix("Apache ")


# ProjectCycle: Project Release
class ProjectCycle(sqlmodel.SQLModel, table=True):
    """A release cycle within a project, e.g. "2.x", "default", or "2026".

    Every project has at least one cycle. Projects whose `version_method` is
    "simple" keep a single cycle named "default" and never expose cycle UI.

    The lifecycle date columns (eod, eos, eol) mirror the most recent
    LifecycleEvent of that kind for the cycle. The events table is the
    source of truth; these columns are kept as denormalised caches so that
    "what is currently planned" reads cheaply.
    """

    # We guarantee that "{project_key}-{cycle}" is unique
    # Therefore we can use that for the key
    cycle_key: str = sqlmodel.Field(default="", primary_key=True, unique=True, **example("example-default"))
    cycle: str = sqlmodel.Field(**example("default"))

    # M-1: ProjectCycle -> Project
    # 1-M: Project -> [ProjectCycle]
    project_key: str = sqlmodel.Field(foreign_key="project.key", ondelete="CASCADE", **example("example"))
    project: Project = sqlmodel.Relationship(back_populates="cycles")
    see_also(Project.cycles)

    # Release-derived cache, updated as releases reach the relevant phases.
    start: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
    )
    begin: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
    )
    latest: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
    )

    # Mirrors the latest LifecycleEvent of the matching kind for this cycle.
    # Writers update both the column and the event row in the same transaction.
    eod: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
    )
    eos: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
    )
    eol: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
    )
    lts: bool = sqlmodel.Field(default=False)

    # 1-M: ProjectCycle -> [Release]
    # M-1: Release -> ProjectCycle
    releases: list["Release"] = sqlmodel.Relationship(back_populates="cycle")

    __table_args__ = (sqlmodel.UniqueConstraint("project_key", "cycle", name="unique_project_cycle"),)


# The release policy fields that a cycle can have its own value for. The rest apply to every cycle
CYCLE_OVERRIDE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "announce_release_subject",
        "announce_release_template",
        "announce_release_template_url",
        "auto_archive_prior_release",
        "download_path_suffix",
        "finish_vote_subject",
        "finish_vote_template",
        "finish_vote_template_url",
        "license_check_mode",
        "min_hours",
        "rat_excludes_url",
        "recipient_defaults",
        "release_checklist",
        "source_excludes_lightweight",
        "source_excludes_rat",
        "start_vote_subject",
        "start_vote_template",
        "start_vote_template_url",
        "vote_comment_template",
        "vote_comment_template_url",
    }
)


# CycleOverrides: Project
class CycleOverrides(sqlmodel.SQLModel, table=True):
    """The release settings that differ for one cycle of a project.

    A row is keyed by the cycle's text, the first capture of the project's `cycle_match`, and not
    by a ProjectCycle row. It stays with that text when the pattern changes, and applies to
    nothing while no release is in a cycle of that text.
    """

    project_key: str = sqlmodel.Field(foreign_key="project.key", ondelete="CASCADE", primary_key=True, index=True)
    cycle: str = sqlmodel.Field(primary_key=True, **example("10.1"))
    # Only the settings that differ, keyed by ReleasePolicy column, each with the value that column
    # would have. recipient_defaults has only the actions that differ
    settings: dict[str, Any] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )

    updated: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))
    updated_by: str | None = sqlmodel.Field(default=None)
    update_type: UpdateType = sqlmodel.Field(default=UpdateType.MANUAL, **example(UpdateType.MANUAL))

    @property
    def override_count(self) -> int:
        """How many settings the cycle overrides, counting each recipient action separately."""
        others = [field for field in self.settings if field != "recipient_defaults"]
        return len(others) + len(self.settings.get("recipient_defaults") or {})

    @property
    def updated_by_display(self) -> str:
        """Who or what last updated the overrides, for display."""
        match self.update_type:
            case UpdateType.BOOTSTRAP:
                return "bootstrap"
            case UpdateType.ASFYAML:
                return ".asf.yaml"
            case UpdateType.ASFYAML_FULL:
                return ".asf.yaml (full)"
            case UpdateType.MANUAL:
                return self.updated_by or "unknown"

    def applied_to(self, policy: "ReleasePolicy | None") -> "ReleasePolicy":
        """A copy of the project's policy with these overrides in place. The copy is never stored."""
        effective = policy.duplicate() if (policy is not None) else ReleasePolicy()
        # A revision stores the policy its checks ran with, and reads it back as a ReleasePolicy, which needs the id
        if policy is not None:
            effective.id = policy.id
        for field, value in self.settings.items():
            if field not in CYCLE_OVERRIDE_FIELDS:
                continue
            if field == "recipient_defaults":
                effective.recipient_defaults = {**effective.recipient_defaults, **value}
            elif field == "license_check_mode":
                effective.license_check_mode = LicenseCheckMode(value)
            else:
                setattr(effective, field, value)
        return effective

    def mark_updated(self, *, by: str, update_type: UpdateType) -> None:
        self.updated = datetime.datetime.now(datetime.UTC)
        self.updated_by = by
        self.update_type = update_type

    def overrides(self, field: str, action: "RecipientAction | None" = None) -> bool:
        """Whether the cycle sets this release policy field itself, or the recipients of this action."""
        if action is not None:
            return action.value in (self.settings.get("recipient_defaults") or {})
        return field in self.settings


# Release: Project ReleasePolicy Revision CheckResult
class Release(sqlmodel.SQLModel, table=True):
    # model_config = compat.SQLModelConfig(extra="forbid", from_attributes=True)

    # We guarantee that "{project.key}-{version}" is unique
    # Therefore we can use that for the key
    key: str = sqlmodel.Field(default="", primary_key=True, unique=True, **example("example-0.0.1"))
    phase: ReleasePhase = sqlmodel.Field(**example(ReleasePhase.RELEASE_CANDIDATE_DRAFT))
    created: datetime.datetime = sqlmodel.Field(
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
        **example(datetime.datetime(2025, 5, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    released: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
        **example(datetime.datetime(2025, 6, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    # Mirrors the latest archive LifecycleEvent for this release - the date it was
    # archived. Null when there's no such event, which includes a release that's
    # archived but undated (a catalogued historical release whose date we don't have);
    # is_archived carries the status. Sourced by whatever archival flow #507 settles on.
    archived: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
        **example(datetime.datetime(2026, 1, 15, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    # The archived status. The archived date above can be null while this is true,
    # for a catalogued historical release we know is archived but can't date
    is_archived: bool = sqlmodel.Field(default=False)
    # Why the release was archived, set alongside is_archived.
    archive_source: ArchiveSource | None = sqlmodel.Field(default=None)
    activity_at: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
        **example(datetime.datetime(2025, 5, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    inactivity_notice_key: str | None = sqlmodel.Field(default=None)
    # Set at start time when the user opts in to archiving the prior release
    # in this cycle when this release is announced.
    archive_prior_release: bool = sqlmodel.Field(default=False)
    expedited: bool = sqlmodel.Field(default=False)

    check_cache_key: str | None = sqlmodel.Field(default=None, **example("ef0ccb0a-3514-4b65-abcd-879850349f74"))

    # Per-release override for the SVN publication path suffix, chosen before the files
    # are published. Null means we've not set one, so fall back to the project policy
    # default; an empty string is a deliberate choice of the distribution root.
    download_path_suffix: str | None = sqlmodel.Field(default=None, **example("incubator/example/0.0.1"))

    # The source commit hash for this release. Auto-filled from the Trusted Publishing
    # attestation when a workflow uploads, or recorded by hand otherwise. Null until we
    # know it.
    commit_hash: str | None = sqlmodel.Field(default=None, **example("1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"))

    # M-1: Release -> Project
    # 1-M: Project -> [Release]
    project_key: str = sqlmodel.Field(foreign_key="project.key", **example("example"))
    project: Project = sqlmodel.Relationship(back_populates="releases_including_embargoed")
    see_also(Project.releases_including_embargoed)

    # M-1: Release -> ProjectCycle
    # 1-M: ProjectCycle -> [Release]
    # cycle_key defaults to "{project_key}-default" via model_post_init below. That
    # fallback is correct for "simple" projects (every project today) and an inert
    # default for semver/calver projects, where writers will compute a real
    # cycle_key from the version string and override it.
    cycle_key: str = sqlmodel.Field(default="", foreign_key="projectcycle.cycle_key", **example("example-default"))
    cycle: "ProjectCycle" = sqlmodel.Relationship(back_populates="releases")
    see_also(ProjectCycle.releases)

    package_managers: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False), **example([])
    )
    # TODO: Not all releases have a version
    # We could either make this str | None, or we could require version to be set on packages only
    # For example, Apache Airflow Providers do not have an overall version
    # They have one version per package, i.e. per provider
    version: str = sqlmodel.Field(**example("0.0.1"))
    sboms: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False), **example([])
    )

    # 1-1: Release -C-> ReleasePolicy
    # 1-1: ReleasePolicy -> Release
    release_policy_id: int | None = sqlmodel.Field(default=None, foreign_key="releasepolicy.id")
    release_policy: Optional["ReleasePolicy"] = sqlmodel.Relationship(
        cascade_delete=True, sa_relationship_kwargs={"cascade": "all, delete-orphan", "single_parent": True}
    )

    vote_mode: VoteMode | None = sqlmodel.Field(default=None, **example(VoteMode.EMAIL))
    voted_revision_number: str | None = sqlmodel.Field(default=None, **example("00001"))
    current_vote_seq: int | None = sqlmodel.Field(default=None, index=True)
    vote_started: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
        **example(datetime.datetime(2025, 5, 5, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    vote_resolved: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
        **example(datetime.datetime(2025, 5, 7, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    podling_thread_id: str | None = sqlmodel.Field(default=None, **example("hmk1lpwnnxn5zsbp8gwh7115h2qm7jrh"))
    vote_thread_url: str | None = sqlmodel.Field(
        default=None, **example("https://lists.apache.org/thread/hmk1lpwnnxn5zsbp8gwh7115h2qm7jrh")
    )

    # 1-M: Release -C-> [Revision]
    # M-1: Revision -> Release
    revisions: list["Revision"] = sqlmodel.Relationship(
        back_populates="release",
        sa_relationship_kwargs={
            "order_by": "Revision.seq",
            "foreign_keys": "[Revision.release_key]",
            "cascade": "all, delete-orphan",
        },
    )

    # 1-M: Release -C-> [CheckResult]
    # M-1: CheckResult -> Release
    check_results: list["CheckResult"] = sqlmodel.Relationship(
        back_populates="release", sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    # 1-M: Release -C-> [BallotPaper]
    # M-1: BallotPaper -> Release
    ballot_papers: list["BallotPaper"] = sqlmodel.Relationship(
        back_populates="release", sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    # 1-M: Release -> [Distribution]
    # M-1: Distribution -> Release
    distributions: list["Distribution"] = sqlmodel.Relationship(
        back_populates="release", sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    # 1-M: Release -> [Artifact]
    # M-1: Artifact -> Release
    artifacts: list["Artifact"] = sqlmodel.Relationship(
        back_populates="release", sa_relationship_kwargs={"cascade": "all, delete", "passive_deletes": True}
    )

    # The combination of key and version must be unique
    __table_args__ = (
        sqlmodel.UniqueConstraint("project_key", "version", name="unique_project_version"),
        sqlalchemy.CheckConstraint(
            "NOT expedited OR vote_mode IS NULL OR vote_mode = 'TRUSTED'",
            name="expedited_vote_mode_trusted",
        ),
    )

    @property
    def committee(self) -> Committee | None:
        """Get the committee for the release."""
        project = self.project
        # Type checker is sure that it can not be None
        # if project is None:
        #     return None
        return project.committee

    @property
    def is_embargoed(self) -> bool:
        return self.expedited and (self.phase != ReleasePhase.RELEASE)

    @property
    def days_since_active(self) -> int:
        """Get the number of whole days since the release was last active."""
        activity = [self.created]
        if self.revisions:
            activity.append(self.revisions[-1].created)
        if self.vote_started is not None:
            activity.append(self.vote_started)
        if self.vote_resolved is not None:
            activity.append(self.vote_resolved)
        if self.released is not None:
            activity.append(self.released)
        now = datetime.datetime.now(datetime.UTC)
        return (now - max(activity)).days

    @property
    def effective_vote_mode(self) -> VoteMode:
        if self.expedited:
            if (self.vote_mode is not None) and (self.vote_mode != VoteMode.TRUSTED):
                raise RuntimeError(f"Expedited release {self.key} has a non-trusted vote mode: {self.vote_mode.value}")
            return VoteMode.TRUSTED
        if (self.phase != ReleasePhase.RELEASE_CANDIDATE_DRAFT) and (self.vote_mode is not None):
            return self.vote_mode
        return self.project.policy_vote_mode

    @property
    def safe_latest_revision_number(self) -> safe.RevisionNumber:
        """Get the typesafe validated name for the Release"""
        return safe.RevisionNumber(self.unwrap_revision_number)

    @property
    def safe_key(self) -> safe.ReleaseKey:
        """Get the typesafe validated name for the Release"""
        return safe.ReleaseKey(self.key)

    @property
    def safe_project_key(self) -> safe.ProjectKey:
        """Get the typesafe validated name for the release project"""
        return safe.ProjectKey(self.project_key)

    @property
    def safe_version_key(self) -> safe.VersionKey:
        """Get the typesafe validated name for the release version"""
        return safe.VersionKey(self.version)

    @property
    def short_display_name(self) -> str:
        """Get the short display name for the release."""
        return f"{self.project.short_display_name} {self.version}"

    @property
    def unwrap_revision_number(self) -> str:
        """Get the revision number for the release, or raise an exception."""
        number = self.latest_revision_number
        if number is None:
            raise ValueError("Release has no revisions")
        return number

    # TODO: How do we give an example for this?
    @pydantic.computed_field
    @property
    def latest_revision_number(self) -> str | None:
        """Get the latest revision number for the release."""
        # The session must still be active for this to work
        number = getattr(self, "_latest_revision_number", None)
        if not (isinstance(number, str) or (number is None)):
            raise ValueError("Latest revision number is not a str or None")
        return number

    def model_post_init(self, _context):
        for name in ("activity_at", "archived", "created", "released", "vote_resolved", "vote_started"):
            value = getattr(self, name)
            if isinstance(value, str):
                setattr(self, name, datetime.datetime.fromisoformat(value))

        if isinstance(self.phase, str):
            self.phase = ReleasePhase(self.phase)

        # Fall back to the project's "default" cycle when no cycle_key is set.
        # See the field comment above for why this is the right phase-1 default.
        if (not self.cycle_key) and self.project_key:
            self.cycle_key = f"{self.project_key}-default"

    # NOTE: This does not work
    # But it we set it with Release.latest_revision_number_query = ..., it might work
    # Not clear that we'd want to do that, though
    # @property
    # def latest_revision_number_query(self) -> expression.ScalarSelect[str]:
    #     return (
    #         sqlmodel.select(validate_instrumented_attribute(Revision.number))
    #         .where(validate_instrumented_attribute(Revision.release_key) == Release.name)
    #         .order_by(validate_instrumented_attribute(Revision.seq).desc())
    #         .limit(1)
    #         .scalar_subquery()
    #     )


# SQL models referencing Committee, Project, or Release


# LifecycleEvent: append-only log of project / cycle / release lifecycle moments.
# Cache columns on Release and ProjectCycle (released, archived, eod, eos, eol)
# mirror the most recent event of each kind for fast read paths; this table is
# the source of truth for ECMA-428 output and audit. See issues #912 and #914.
#
# Search invariants for #914's three shapes (project, project+cycle, project+cycle+version):
#   - version-scoped events (release, archive, withdraw) carry both version_key
#     and cycle_key (the release's cycle), so cycle history queries find them.
#   - cycle-scoped events (eod, eos, eol) carry cycle_key only.
#   - project-scoped events (none today) would carry neither.
class LifecycleEvent(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)

    project_key: str = sqlmodel.Field(foreign_key="project.key", ondelete="CASCADE", **example("example"))

    cycle_key: str | None = sqlmodel.Field(
        default=None, foreign_key="projectcycle.cycle_key", **example("example-default")
    )

    version_key: str | None = sqlmodel.Field(
        default=None, foreign_key="release.key", ondelete="CASCADE", **example("example-0.0.1")
    )

    event: LifecycleEventType = sqlmodel.Field(**example(LifecycleEventType.RELEASE))

    # When the event takes effect. Past for things that have happened, future for
    # planned milestones such as a planned eol date years out.
    effective: datetime.datetime = sqlmodel.Field(
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
        **example(datetime.datetime(2026, 1, 15, 1, 2, 3, tzinfo=datetime.UTC)),
    )

    # When the row was recorded (ECMA-428 `published`); may post-date `effective`
    # for a retroactive entry. The eventId sequence is the auto-increment id, so a
    # row recorded later sorts later whatever date it took effect.
    published: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )

    # Set only on withdraw rows; points at the event being retracted.
    target_event_id: int | None = sqlmodel.Field(default=None, foreign_key="lifecycleevent.id", index=True)

    # Supporting links: vote thread, announce@ message, GitHub issue, etc.
    reference_urls: list[str] = sqlmodel.Field(
        default_factory=list,
        sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False),
        **example([]),
    )

    __table_args__ = (
        sqlalchemy.Index("ix_lifecycleevent_project_event", "project_key", "event"),
        sqlalchemy.Index("ix_lifecycleevent_cycle_event", "cycle_key", "event"),
        sqlalchemy.Index("ix_lifecycleevent_version_event", "version_key", "event"),
    )

    @classmethod
    def withdrawing(
        cls,
        target_event_id: int,
        *,
        project_key: str,
        cycle_key: str | None,
        version_key: str | None,
        when: datetime.datetime,
    ) -> "LifecycleEvent":
        # A withdraw row retracts an earlier event in the append-only trail, pointing back
        # at it by id. effective and published share one instant, since a withdraw records
        # itself rather than standing in for a planned date. The caller finds the prior
        # event and hands its id in, keeping the differing lookups at the call sites.
        return cls(
            project_key=project_key,
            cycle_key=cycle_key,
            version_key=version_key,
            event=LifecycleEventType.WITHDRAW,
            effective=when,
            published=when,
            target_event_id=target_event_id,
        )


# BallotPaper: Release
class BallotPaper(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)

    # M-1: BallotPaper -> Release
    # 1-M: Release -C-> [BallotPaper]
    release_key: str = sqlmodel.Field(foreign_key="release.key", ondelete="CASCADE", index=True)
    release: Release = sqlmodel.Relationship(back_populates="ballot_papers")

    vote_seq: int
    vote_round: int | None = None
    vote_mode: VoteMode
    voter_asf_uid: str
    voter_fullname: str
    choice: VoteChoice
    comment: str = sqlmodel.Field(default="")
    is_binding_at_cast: bool
    revision_number_at_cast: str
    receipt_message_id: str
    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )

    def model_post_init(self, _context):
        if isinstance(self.choice, str):
            self.choice = VoteChoice(self.choice)

        if isinstance(self.created, str):
            self.created = datetime.datetime.fromisoformat(self.created)

    @property
    def safe_revision_number_at_cast(self) -> safe.RevisionNumber:
        """Get the typesafe validated revision number recorded when the ballot was cast"""
        return safe.RevisionNumber(self.revision_number_at_cast)

    __table_args__ = (
        sqlalchemy.Index(
            "ix_ballotpaper_release_vote_round_voter_id",
            "release_key",
            "vote_seq",
            "vote_round",
            "voter_asf_uid",
            "id",
        ),
        sqlalchemy.Index("ix_ballotpaper_receipt_message_id", "receipt_message_id", unique=True),
        sqlalchemy.Index("ix_ballotpaper_release_vote_seq", "release_key", "vote_seq"),
    )


# CheckResult: Release
class CheckResult(sqlmodel.SQLModel, table=True):
    # TODO: We have default=None here with a field typed int, not int | None
    id: int = sqlmodel.Field(default=None, primary_key=True, **example(123))

    # M-1: CheckResult -> Release
    # 1-M: Release -C-> [CheckResult]
    release_key: str = sqlmodel.Field(
        foreign_key="release.key", ondelete="CASCADE", index=True, **example("example-0.0.1")
    )
    release: Release = sqlmodel.Relationship(back_populates="check_results")

    # We don't call this latest_revision_number, because it might not be the latest
    revision_number: str | None = sqlmodel.Field(default=None, index=True, **example("00005"))
    checker: str = sqlmodel.Field(**example("atr.tasks.checks.license.files"))
    checker_version: str | None = sqlmodel.Field(default=None, **example("2"))

    primary_rel_path: str | None = sqlmodel.Field(
        default=None, index=True, **example("apache-example-0.0.1-source.tar.gz")
    )
    member_rel_path: str | None = sqlmodel.Field(default=None, index=True, **example("apache-example-0.0.1/pom.xml"))
    created: datetime.datetime = sqlmodel.Field(
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
        **example(datetime.datetime(2025, 5, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    status: CheckResultStatus = sqlmodel.Field(default=CheckResultStatus.NOTE, **example(CheckResultStatus.NOTE))
    message: str = sqlmodel.Field(**example("sha512 matches for apache-example-0.0.1/pom.xml"))
    data: Any = sqlmodel.Field(
        sa_column=sqlalchemy.Column(sqlalchemy.JSON), **example({"expected": "...", "found": "..."})
    )
    inputs_hash: str | None = sqlmodel.Field(default=None, index=True, **example("blake3:7f83b1657ff1fc..."))
    cached: bool = sqlmodel.Field(default=False, **example(False))

    @property
    def safe_primary_rel_path(self) -> safe.RelPath | None:
        """Get the typesafe validated relative path for the check result, if set."""
        return safe.RelPath(self.primary_rel_path) if self.primary_rel_path else None


class CheckResultIgnore(sqlmodel.SQLModel, table=True):
    id: int = sqlmodel.Field(default=None, primary_key=True, **example(123))
    asf_uid: str = sqlmodel.Field(**example("user"))
    created: datetime.datetime = sqlmodel.Field(
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
        **example(datetime.datetime(2025, 5, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    project_key: str = sqlmodel.Field(foreign_key="project.key", **example("example"))
    release_glob: str | None = sqlmodel.Field(**example("example-0.0.*"))
    revision_number: str | None = sqlmodel.Field(**example("00001"))
    checker_glob: str | None = sqlmodel.Field(**example("atr.tasks.checks.license.files"))
    primary_rel_path_glob: str | None = sqlmodel.Field(**example("apache-example-0.0.1-*.tar.gz"))
    member_rel_path_glob: str | None = sqlmodel.Field(**example("apache-example-0.0.1/*.xml"))
    status: CheckResultStatusIgnore | None = sqlmodel.Field(
        default=None,
        **example(CheckResultStatusIgnore.CONCERN),
    )
    message_glob: str | None = sqlmodel.Field(**example("sha512 matches for apache-example-0.0.1/*.xml"))

    def model_post_init(self, _context):
        if isinstance(self.created, str):
            self.created = datetime.datetime.fromisoformat(self.created)


# Distribution: Release
class Distribution(sqlmodel.SQLModel, table=True):
    release_key: str = sqlmodel.Field(foreign_key="release.key", ondelete="CASCADE", primary_key=True, index=True)
    release: Release = sqlmodel.Relationship(back_populates="distributions")
    platform: DistributionPlatform = sqlmodel.Field(primary_key=True, index=True)
    owner_namespace: str = sqlmodel.Field(primary_key=True, index=True, default="")
    package: str = sqlmodel.Field(primary_key=True, index=True)
    version: str = sqlmodel.Field(primary_key=True, index=True)
    staging: bool = sqlmodel.Field(default=False)
    status: DistributionStatus = sqlmodel.Field(default=DistributionStatus.FOUND)
    retries: int = sqlmodel.Field(default=0)
    last_checked: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))
    # Set together, and only on IGNORED rows
    ignored_by: str | None = sqlmodel.Field(default=None)
    ignored_reason: str | None = sqlmodel.Field(default=None)
    upload_date: datetime.datetime | None = sqlmodel.Field(default=None)
    api_url: str | None = sqlmodel.Field(default=None)
    web_url: str | None = sqlmodel.Field(default=None)
    # The address of the staging repository the row was recorded from, which is None for a row
    # recorded one package at a time
    staging_repository: str | None = sqlmodel.Field(default=None)
    # The checksum the platform must publish for the version before it is marked as found, as
    # algorithm:hex
    checksum: str | None = sqlmodel.Field(default=None)
    created_by: str | None = sqlmodel.Field(default=None)
    # The API response can be huge, e.g. from npm
    # So we do not store it in the database
    # api_response: Any = sqlmodel.Field(sa_column=sqlalchemy.Column(sqlalchemy.JSON))

    def distribution_data(self, details: bool = False) -> "distribution.Data":
        """Get a distribution data object"""
        from . import distribution

        return distribution.Data(
            platform=self.platform,
            owner_namespace=safe.OwnerNamespace(self.owner_namespace) if self.owner_namespace else None,
            package=safe.PackageName(self.package),
            version=safe.VersionKey(self.version),
            details=details,
            checksum=safe.Checksum(self.checksum) if self.checksum else None,
        )

    @property
    def identifier(self) -> str:
        def normal(text: str) -> str:
            return text.replace(" ", "_").lower()

        name = normal(self.platform.value.name)
        package = normal(self.package)
        version = normal(self.version)
        return f"{name}-{package}-{version}"

    @property
    def is_found(self) -> bool:
        """True for a non-staging distribution that has been found."""
        return (not self.staging) and (self.status == DistributionStatus.FOUND)

    @property
    def is_outstanding(self) -> bool:
        """True for a distribution that is still being looked for."""
        return self.status == DistributionStatus.CHECKING

    @property
    def is_staged(self) -> bool:
        """True for a distribution found on staging, and not since found as a release."""
        return self.staging and ((self.upload_date is not None) or (self.staging_repository is not None))

    @property
    def safe_release_key(self) -> safe.ReleaseKey:
        """Get the typesafe validated name for the distribution release"""
        return safe.ReleaseKey(self.release_key)

    @property
    def title(self) -> str:
        return f"{self.platform.value.name} {self.package} {self.version}"


# # DistributionChannel: Project
# class DistributionChannel(sqlmodel.SQLModel, table=True):
#     id: int = sqlmodel.Field(default=None, primary_key=True)
#     name: str = sqlmodel.Field(index=True, unique=True)
#     url: str
#     credentials: str
#     is_test: bool = sqlmodel.Field(default=False)
#     automation_endpoint: str
#
#     project_key: str = sqlmodel.Field(foreign_key="project.name")
#
#     # M-1: DistributionChannel -> Project
#     # 1-M: Project -> [DistributionChannel]
#     project: Project = sqlmodel.Relationship(back_populates="distribution_channels")
#     see_also(Project.distribution_channels)


# ExpectedDistribution: Project
class ExpectedDistribution(sqlmodel.SQLModel, table=True):
    # A package each release of the project is expected to have on a platform. version_pattern is
    # the package's version written with tokens for the release, such as {{VERSION}}-jdk17
    project_key: str = sqlmodel.Field(foreign_key="project.key", ondelete="CASCADE", primary_key=True, index=True)
    platform: DistributionPlatform = sqlmodel.Field(primary_key=True)
    owner_namespace: str = sqlmodel.Field(primary_key=True, default="")
    package: str = sqlmodel.Field(primary_key=True)
    version_pattern: str = sqlmodel.Field(primary_key=True, default="{{VERSION}}")
    created_by: str | None = sqlmodel.Field(default=None)

    def version_for(self, version: str) -> str:
        """The package version expected for a release of the given version."""
        resolved = self.version_pattern.replace("{{MAJOR_VERSION}}", version.partition(".")[0])
        return resolved.replace("{{PROJECT_KEY}}", self.project_key).replace("{{VERSION}}", version)


# ProjectSecurityOptions: Project
class ProjectSecurityOptions(sqlmodel.SQLModel, table=True):
    # Settings for a project that only a PMC member sets, in ATR. Kept off Project and
    # ReleasePolicy so that nothing which reads .asf.yaml can set them
    project_key: str = sqlmodel.Field(foreign_key="project.key", ondelete="CASCADE", primary_key=True)
    # Which GitHub Actions workflow runs can upload to the project, beyond the checks every
    # upload gets. An empty field restricts nothing
    github_upload_workflow_paths: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    # "branch", "tag", or empty for either
    github_upload_ref_type: str = sqlmodel.Field(default="")
    github_upload_ref_patterns: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    keyserver_upload: bool = sqlmodel.Field(default=False)


# SigningCertificate: Committee SigningKey
class SigningCertificate(sqlmodel.SQLModel, table=True):
    # The fingerprint of the certificate's primary key, stored as lowercase hex. The keys which can
    # actually sign, this primary among them, are the SigningKey rows hanging off this row
    fingerprint: str = sqlmodel.Field(
        primary_key=True, unique=True, **example("0123456789abcdef0123456789abcdef01234567")
    )
    # Latest self signature
    latest_self_signature: datetime.datetime | None = sqlmodel.Field(
        default=None, sa_column=sqlalchemy.Column(UTCDateTime)
    )
    # The primary UID declared in the key
    primary_declared_uid: str | None = sqlmodel.Field(**example("User <user@example.org>"))
    # The secondary UIDs declared in the key
    secondary_declared_uids: list[str] = sqlmodel.Field(
        default_factory=list,
        sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False),
        **example(["User <user@example.net>"]),
    )
    # The UID used by Apache, if available
    apache_uid: str | None = sqlmodel.Field(**example("user"))
    # The ASCII armored key
    ascii_armored_key: str = sqlmodel.Field(
        **example("-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n...\n-----END PGP PUBLIC KEY BLOCK-----\n")
    )
    deleted: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))
    historic_use: bool = sqlmodel.Field(default=False)

    # M-M: SigningCertificate -> [Committee]
    # M-M: Committee -> [SigningCertificate]
    committees: list[Committee] = sqlmodel.Relationship(back_populates="signing_certificates", link_model=KeyLink)

    # 1-M: SigningCertificate -> [SigningKey]
    signing_keys: list["SigningKey"] = sqlmodel.Relationship(back_populates="certificate")

    def model_post_init(self, _context):
        if isinstance(self.latest_self_signature, str):
            self.latest_self_signature = datetime.datetime.fromisoformat(self.latest_self_signature)


# SigningKey: SigningCertificate
class SigningKey(sqlmodel.SQLModel, table=True):
    # A key which can carry a signature, being either a certificate's primary key or one of its
    # subkeys. Its expiry, revocation and signing capability are its own, distinct from the primary's
    fingerprint: str = sqlmodel.Field(
        primary_key=True, unique=True, **example("0123456789abcdef0123456789abcdef01234567")
    )
    certificate_fingerprint: str = sqlmodel.Field(
        foreign_key="signingcertificate.fingerprint",
        ondelete="CASCADE",
        index=True,
        **example("0123456789abcdef0123456789abcdef01234567"),
    )
    # True for the certificate's own primary key, of which there is exactly one per certificate
    is_primary: bool = sqlmodel.Field(default=False, index=True)
    # The legacy 16 hex digit key identifier, which signatures may cite instead of a fingerprint
    key_id: str = sqlmodel.Field(index=True, **example("0123456789abcdef"))
    # The algorithm is an RFC 4880 algorithm ID
    algorithm: int = sqlmodel.Field(**example(1))
    # Key length in bits
    length: int = sqlmodel.Field(**example(4096))
    created: datetime.datetime = sqlmodel.Field(
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
        **example(datetime.datetime(2025, 5, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    # This key's own expiry, counted from its own creation
    expires: datetime.datetime | None = sqlmodel.Field(default=None, sa_column=sqlalchemy.Column(UTCDateTime))
    # True where this key carries a revocation, or hangs beneath a primary which does
    revoked: bool = sqlmodel.Field(default=False)
    # False only where the key declares capabilities which exclude signing
    can_sign: bool = sqlmodel.Field(default=True)

    # M-1: SigningKey -> SigningCertificate
    certificate: SigningCertificate = sqlmodel.Relationship(back_populates="signing_keys")

    def model_post_init(self, _context):
        if isinstance(self.created, str):
            self.created = datetime.datetime.fromisoformat(self.created)

        if isinstance(self.expires, str):
            self.expires = datetime.datetime.fromisoformat(self.expires)


# Quarantined: Release
class Quarantined(sqlmodel.SQLModel, table=True):
    id: int | None = sqlmodel.Field(default=None, primary_key=True)

    # M-1: Quarantined -> Release
    release_key: str = sqlmodel.Field(
        foreign_key="release.key", ondelete="CASCADE", index=True, **example("example-0.0.1")
    )
    release: Release = sqlmodel.Relationship(
        sa_relationship_kwargs={
            "foreign_keys": "[Quarantined.release_key]",
        },
    )

    asf_uid: str = sqlmodel.Field(**example("user"))
    prior_revision_key: str | None = sqlmodel.Field(default=None, **example("example-0.0.1 00005"))
    status: QuarantineStatus = sqlmodel.Field(
        default=QuarantineStatus.PENDING, index=True, **example(QuarantineStatus.PENDING)
    )
    token: str = sqlmodel.Field(**example("0123456789abcdef0123456789abcdef"))
    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
        **example(datetime.datetime(2025, 5, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    completed: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=True),
        **example(datetime.datetime(2025, 5, 1, 1, 32, 3, tzinfo=datetime.UTC)),
    )
    file_metadata: list[QuarantineFileEntryV1] | None = sqlmodel.Field(
        default=None, sa_column=sqlalchemy.Column(QuarantineFileMetadataJSON)
    )
    use_check_cache: bool = sqlmodel.Field(default=True, **example(True))
    description: str | None = sqlmodel.Field(default=None, **example("Upload from web compose flow"))

    def model_post_init(self, _context):
        if isinstance(self.created, str):
            self.created = datetime.datetime.fromisoformat(self.created)

        if isinstance(self.completed, str):
            self.completed = datetime.datetime.fromisoformat(self.completed)

        if isinstance(self.status, str):
            self.status = QuarantineStatus(self.status)


# ReleaseFileState: Revision
class ReleaseFileState(sqlmodel.SQLModel, table=True):
    release_key: str = sqlmodel.Field(primary_key=True, **example("example-0.0.1"))
    path: str = sqlmodel.Field(primary_key=True, **example("apache-example-0.0.1-src.tar.gz"))
    since_revision_seq: int = sqlmodel.Field(primary_key=True, **example(1))
    present: bool = sqlmodel.Field(**example(True))
    content_hash: str | None = sqlmodel.Field(default=None, **example("blake3:7f83b1657ff1fc..."))
    classification: str | None = sqlmodel.Field(default=None, **example("source"))
    provenance: dict[str, Any] | None = sqlmodel.Field(
        default=None, sa_column=sqlalchemy.Column(SafeJSON, nullable=True)
    )
    # Null when the file is absent, and on rows written before sizes were recorded
    size: int | None = sqlmodel.Field(default=None, **example(1048576))

    __table_args__ = (
        sqlalchemy.ForeignKeyConstraint(
            ["release_key", "since_revision_seq"],
            ["revision.release_key", "revision.seq"],
            ondelete="CASCADE",
        ),
        sqlalchemy.CheckConstraint(
            """
            (
                (present = 1 AND content_hash IS NOT NULL AND classification IS NOT NULL)
                OR
                (present = 0 AND content_hash IS NULL AND classification IS NULL AND provenance IS NULL)
            )
            """,
            name="valid_release_file_state",
        ),
    )


# Artifact: Project, Release, Signing Key
class Artifact(sqlmodel.SQLModel, table=True):
    project_key: str = sqlmodel.Field(
        primary_key=True, foreign_key="project.key", ondelete="CASCADE", **example("example")
    )
    version: str = sqlmodel.Field(primary_key=True, **example("0.0.1"))
    artifact_path: str = sqlmodel.Field(primary_key=True, **example("apache-example-0.0.1.tar.gz"))
    # Link to ATR release record when one exists - null for historical SVN artifacts
    release_key: str | None = sqlmodel.Field(
        default=None, foreign_key="release.key", ondelete="CASCADE", index=True, **example("example-0.0.1")
    )
    # Fingerprint of the key which signed the artifact, which is a subkey wherever one was used
    key_fingerprint: str | None = sqlmodel.Field(
        default=None,
        foreign_key="signingkey.fingerprint",
        ondelete="RESTRICT",
        index=True,
        **example("0123456789abcdef0123456789abcdef01234567"),
    )
    # Path to the .asc detached signature file
    signature_path: str | None = sqlmodel.Field(default=None, **example("apache-example-0.0.1.tar.gz.asc"))
    signature_sha3_256: str | None = sqlmodel.Field(
        default=None,
        index=True,
        **example("da43c7a4d3d1e8408d3f0ac0f624a1e1f6c0d1c1a4d1a3b31843b6d15c2f2f2f"),
    )
    # Path to the strongest available checksum file (SHA-512 preferred over SHA-256 over MD5)
    checksum_path: str | None = sqlmodel.Field(default=None, **example("apache-example-0.0.1.tar.gz.sha512"))
    # Path to the paired CycloneDX SBOM, if one rides alongside the artifact (.cdx.json preferred over .cdx.xml)
    sbom_path: str | None = sqlmodel.Field(default=None, **example("apache-example-0.0.1.tar.gz.cdx.json"))
    classification: str | None = sqlmodel.Field(default=None, **example("source"))
    # Per-artifact SVN revision - not all artifacts in a release are added in the same commit
    svn_revision: int | None = sqlmodel.Field(default=None, index=True, **example(12345))
    # ASF UID of whoever committed svn_revision, for files ATR didn't publish. ATR commits its own
    # as the tool, so who published those is on the release
    svn_committer: str | None = sqlmodel.Field(default=None, **example("user"))
    # True when the artifact came through ATR rather than being catalogued from dist
    managed: bool = sqlmodel.Field(default=False)
    # When the artifact was published: the release date for ATR, the commit date for a
    # dist detection, the find date for a historical catalogue entry
    dated: datetime.datetime | None = sqlmodel.Field(
        default=None,
        sa_column=sqlalchemy.Column(UTCDateTime),
        **example(datetime.datetime(2025, 6, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    # The artifact's directory under the dist root: the committee dir (incubator prefix for a
    # podling) plus the release sub-path. artifact_path is the file name within it, and the
    # signature, checksum and SBOM share the directory
    download_path_suffix: str | None = sqlmodel.Field(default=None, **example("incubator/example/0.0.1"))

    # M-1: Artifact -> Release
    # 1-M: Release -> [Artifact]
    release: Release | None = sqlmodel.Relationship(back_populates="artifacts")

    @property
    def safe_version_key(self) -> safe.VersionKey:
        """Get the typesafe validated version for the Artifact"""
        return safe.VersionKey(self.version)


# ReleasePolicy: Project
class ReleasePolicy(sqlmodel.SQLModel, table=True):
    id: int = sqlmodel.Field(default=None, primary_key=True)
    # Default email recipients per action, keyed by action ("vote", "announce", "vote_result").
    # Each entry is {"to": str, "cc": list[str], "bcc": list[str]}. Stored values
    # are advisory: any address that isn't permitted at send time is dropped.
    recipient_defaults: dict[str, Any] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    min_hours: int | None = sqlmodel.Field(default=None)
    release_checklist: str = sqlmodel.Field(default="")
    vote_comment_template: str = sqlmodel.Field(default="")
    vote_comment_template_url: str = sqlmodel.Field(default="")
    start_vote_subject: str = sqlmodel.Field(default="")
    start_vote_template: str = sqlmodel.Field(default="")
    start_vote_template_url: str = sqlmodel.Field(default="")
    finish_vote_subject: str = sqlmodel.Field(default="")
    finish_vote_template: str = sqlmodel.Field(default="")
    finish_vote_template_url: str = sqlmodel.Field(default="")
    announce_release_subject: str = sqlmodel.Field(default="")
    announce_release_template: str = sqlmodel.Field(default="")
    announce_release_template_url: str = sqlmodel.Field(default="")
    binary_artifact_paths: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    source_artifact_paths: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    license_check_mode: LicenseCheckMode = sqlmodel.Field(default=LicenseCheckMode.RAT)
    source_excludes_lightweight: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    source_excludes_rat: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    rat_excludes_url: str = sqlmodel.Field(default="")
    github_repository_name: str = sqlmodel.Field(default="")
    file_tag_mappings: dict[str, Any] = sqlmodel.Field(
        default_factory=dict, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    github_vote_workflow_path: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    github_finish_workflow_path: list[str] = sqlmodel.Field(
        default_factory=list, sa_column=sqlalchemy.Column(sqlalchemy.JSON, nullable=False)
    )
    auto_archive_prior_release: bool = sqlmodel.Field(default=False)
    download_path_suffix: str = sqlmodel.Field(default="")
    # Every artifact filename must contain the release version
    require_version_in_filenames: bool = sqlmodel.Field(default=False)

    # 1-1: ReleasePolicy -> Project
    # 1-1: Project -C-> ReleasePolicy
    project: Project = sqlmodel.Relationship(back_populates="release_policy")

    def duplicate(self) -> "ReleasePolicy":
        # Cannot call this .copy because that's an existing BaseModel method
        return ReleasePolicy(
            recipient_defaults=copy.deepcopy(self.recipient_defaults),
            min_hours=self.min_hours,
            release_checklist=self.release_checklist,
            vote_comment_template=self.vote_comment_template,
            vote_comment_template_url=self.vote_comment_template_url,
            start_vote_subject=self.start_vote_subject,
            start_vote_template=self.start_vote_template,
            start_vote_template_url=self.start_vote_template_url,
            finish_vote_subject=self.finish_vote_subject,
            finish_vote_template=self.finish_vote_template,
            finish_vote_template_url=self.finish_vote_template_url,
            announce_release_subject=self.announce_release_subject,
            announce_release_template=self.announce_release_template,
            announce_release_template_url=self.announce_release_template_url,
            binary_artifact_paths=list(self.binary_artifact_paths),
            source_artifact_paths=list(self.source_artifact_paths),
            license_check_mode=self.license_check_mode,
            source_excludes_lightweight=list(self.source_excludes_lightweight),
            source_excludes_rat=list(self.source_excludes_rat),
            rat_excludes_url=self.rat_excludes_url,
            github_repository_name=self.github_repository_name,
            file_tag_mappings=dict(self.file_tag_mappings),
            github_vote_workflow_path=list(self.github_vote_workflow_path),
            github_finish_workflow_path=list(self.github_finish_workflow_path),
            auto_archive_prior_release=self.auto_archive_prior_release,
            download_path_suffix=self.download_path_suffix,
            require_version_in_filenames=self.require_version_in_filenames,
        )


# Revision: Release
class Revision(sqlmodel.SQLModel, table=True):
    key: str = sqlmodel.Field(default="", primary_key=True, unique=True, **example("example-0.0.1 00002"))

    # M-1: Revision -> Release
    # 1-M: Release -C-> [Revision]
    release_key: str | None = sqlmodel.Field(default=None, foreign_key="release.key", **example("example-0.0.1"))
    release: Release = sqlmodel.Relationship(
        back_populates="revisions",
        sa_relationship_kwargs={
            "foreign_keys": "[Revision.release_key]",
        },
    )

    seq: int = sqlmodel.Field(default=0, **example(1))
    # This was designed as a property, but it's better for it to be a column
    # That way, we can do dynamic Release.latest_revision_number construction easier
    number: str = sqlmodel.Field(default="", **example("00002"))
    asfuid: str = sqlmodel.Field(**example("user"))
    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
        **example(datetime.datetime(2025, 5, 1, 1, 2, 3, tzinfo=datetime.UTC)),
    )
    phase: ReleasePhase = sqlmodel.Field(**example(ReleasePhase.RELEASE_CANDIDATE_DRAFT))

    # 1-1: Revision -> Revision
    # 1-1: Revision -> Revision
    parent_key: str | None = sqlmodel.Field(default=None, foreign_key="revision.key", **example("example-0.0.1 00001"))
    parent: Optional["Revision"] = sqlmodel.Relationship(
        sa_relationship_kwargs=dict(
            remote_side=lambda: Revision.key,
            uselist=False,
            primaryjoin=lambda: Revision.parent_key == Revision.key,
            back_populates="child",
        )
    )

    # 1-1: Revision -> Revision
    # 1-1: Revision -> Revision
    child: Optional["Revision"] = sqlmodel.Relationship(back_populates="parent")

    description: str | None = sqlmodel.Field(default=None, **example("This is a description"))
    merge_base_revision_key: str | None = sqlmodel.Field(default=None, **example("example-0.0.1 00001"))
    tag: str | None = sqlmodel.Field(default=None, **example("rc1"))
    was_quarantined: bool = sqlmodel.Field(default=False, **example(False))

    @property
    def safe_number(self) -> safe.RevisionNumber:
        """Get the typesafe validated number for the revision"""
        return safe.RevisionNumber(self.number)

    def model_post_init(self, _context):
        if isinstance(self.created, str):
            self.created = datetime.datetime.fromisoformat(self.created)

        if isinstance(self.phase, str):
            self.phase = ReleasePhase(self.phase)

    __table_args__ = (
        sqlmodel.UniqueConstraint("release_key", "seq", name="uq_revision_release_seq"),
        sqlmodel.UniqueConstraint("release_key", "number", name="uq_revision_release_number"),
    )


# User
class User(sqlmodel.SQLModel, table=True):
    asfuid: str = sqlmodel.Field(primary_key=True, **example("user"))
    name: str | None = sqlmodel.Field(default=None, **example("Alice Example"))
    preferences: UserPreferencesEntry = sqlmodel.Field(
        default_factory=UserPreferencesEntry, sa_column=sqlalchemy.Column(UserPreferencesJSON, nullable=False)
    )


class VoteIdentification(sqlmodel.SQLModel, table=True):
    release_key: str = sqlmodel.Field(foreign_key="release.key", primary_key=True, ondelete="CASCADE")
    asf_eid: str = sqlmodel.Field(primary_key=True)
    voter_asf_uid: str = sqlmodel.Field()
    asf_uid: str = sqlmodel.Field()
    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )


class VoteInterpretation(sqlmodel.SQLModel, table=True):
    release_key: str = sqlmodel.Field(foreign_key="release.key", primary_key=True, ondelete="CASCADE")
    asf_eid: str = sqlmodel.Field(primary_key=True)
    choice: VoteChoice = sqlmodel.Field()
    asf_uid: str = sqlmodel.Field()
    created: datetime.datetime = sqlmodel.Field(
        default_factory=lambda: datetime.datetime.now(datetime.UTC),
        sa_column=sqlalchemy.Column(UTCDateTime, nullable=False),
    )


# WorkflowStatus:
class WorkflowStatus(sqlmodel.SQLModel, table=True):
    workflow_id: str = sqlmodel.Field(primary_key=True, index=True)
    run_id: int = sqlmodel.Field(primary_key=True, index=True)
    project_key: str = sqlmodel.Field(index=True)
    task_id: int | None = sqlmodel.Field(default=None, foreign_key="task.id", ondelete="SET NULL")
    task: Task = sqlmodel.Relationship(back_populates="workflow")
    status: str = sqlmodel.Field()
    message: str | None = sqlmodel.Field(default=None)


def notification_dedup_hash(level: NotificationLevel, message: str, link: str | None, link_text: str | None) -> str:
    encoded = json.dumps([level.value, message, link, link_text])
    return hashlib.sha3_256(encoded.encode()).hexdigest()


def notification_insert(
    asf_uid: str,
    message: str,
    level: NotificationLevel,
    link: str | None = None,
    link_text: str | None = None,
    is_admin: bool = False,
) -> sqlite.Insert:
    return (
        sqlite.insert(Notification)
        .values(
            asf_uid=asf_uid,
            created=datetime.datetime.now(datetime.UTC),
            level=level,
            message=message,
            link=link,
            link_text=link_text,
            dedup_hash=notification_dedup_hash(level, message, link, link_text),
            is_admin=is_admin,
        )
        .on_conflict_do_update(
            index_elements=["asf_uid", "dedup_hash"],
            set_={"is_admin": is_admin},
            where=validate_instrumented_attribute(Notification.is_admin) != is_admin,
        )
        .execution_options(populate_existing=True)
    )


def revision_key(release_key: safe.ReleaseKey | str, number: str) -> str:
    return f"{release_key} {number}"


@event.listens_for(Revision, "before_insert")
def populate_revision_sequence_and_key(
    _mapper: orm.Mapper, connection: sqlalchemy.engine.Connection, revision: Revision
) -> None:
    # We require Revision.release_key to have been set
    if not revision.release_key:
        # Raise an exception
        # Otherwise, Revision.key would be "", Revision.seq 0, and Revision.number ""
        raise RuntimeError("Cannot populate revision sequence and key without release_key")

    # Allocate the next sequence number from the counter table
    # This ensures that sequence numbers are never reused, even after release deletion
    # Uses ON CONFLICT DO UPDATE with RETURNING
    upsert_stmt = (
        sqlite.insert(RevisionCounter)
        .values(release_key=revision.release_key, last_allocated_number=1)
        .on_conflict_do_update(
            index_elements=["release_key"],
            set_={"last_allocated_number": sqlalchemy.text("last_allocated_number + 1")},
        )
        .returning(sqlalchemy.literal_column("last_allocated_number"))
    )
    result = connection.execute(upsert_stmt)
    new_seq = result.scalar_one()

    revision.seq = new_seq
    revision.number = str(new_seq).zfill(5)
    revision.key = revision_key(revision.release_key, revision.number)

    # Find the actual parent for the parent_name foreign key
    # We cannot assume that the parent exists
    parent_stmt = (
        sqlmodel.select(validate_instrumented_attribute(Revision.key))
        .where(validate_instrumented_attribute(Revision.release_key) == revision.release_key)
        .order_by(sqlalchemy.desc(validate_instrumented_attribute(Revision.seq)))
        .limit(1)
    )
    parent_row = connection.execute(parent_stmt).fetchone()
    if parent_row is not None:
        revision.parent_key = parent_row[0]


@event.listens_for(Project, "after_insert")
def populate_default_project_cycle(_mapper: orm.Mapper, connection: sqlalchemy.Connection, project: Project) -> None:
    # Every project gets a "default" cycle automatically so Release.cycle_key
    # has a valid FK target without writers having to do the bookkeeping. For
    # "simple" projects this is the only cycle they'll ever have; semver and
    # calver projects get additional cycles when versions match cycle_match.
    connection.execute(
        sqlite.insert(ProjectCycle)
        .values(
            cycle_key=f"{project.key}-default",
            cycle="default",
            project_key=project.key,
            lts=False,
        )
        .on_conflict_do_nothing(index_elements=["cycle_key"])
    )


@event.listens_for(Release, "before_insert")
def check_release_key(_mapper: orm.Mapper, _connection: sqlalchemy.Connection, release: Release) -> None:
    if release.key == "":
        # Quiet the type checker
        project_key = getattr(release, "project_key", None)
        version = getattr(release, "version", None)
        if (project_key is None) or (version is None):
            raise ValueError("Cannot generate release key without project_key and version")
        release.key = release_key(project_key, version)


def latest_revision_number_query(release_key: str | None = None) -> expression.ScalarSelect[str]:
    if release_key is None:
        query_release_key = Release.key
    else:
        query_release_key = release_key
    return (
        sqlmodel.select(validate_instrumented_attribute(Revision.number))
        .where(validate_instrumented_attribute(Revision.release_key) == query_release_key)
        .order_by(validate_instrumented_attribute(Revision.seq).desc())
        .limit(1)
        .scalar_subquery()
    )


@overload
def release_key(project_key: safe.ProjectKey, version_key: safe.VersionKey) -> safe.ReleaseKey: ...


@overload
def release_key(project_key: str, version_key: str) -> str: ...


def release_key(project_key: safe.ProjectKey | str, version_key: safe.VersionKey | str) -> safe.ReleaseKey | str:
    """Return the release name for a given project and version."""
    key = f"{project_key}-{version_key}"
    if isinstance(project_key, safe.ProjectKey) and isinstance(version_key, safe.VersionKey):
        return safe.ReleaseKey(key)
    return key


def validate_instrumented_attribute(obj: Any) -> orm.InstrumentedAttribute:
    """Check if the given object is an InstrumentedAttribute."""
    if not isinstance(obj, orm.InstrumentedAttribute):
        raise ValueError(f"Object must be an orm.InstrumentedAttribute, got: {type(obj)}")
    return obj


RELEASE_LATEST_REVISION_NUMBER: Final = (
    sqlalchemy.select(validate_instrumented_attribute(Revision.number))
    .where(validate_instrumented_attribute(Revision.release_key) == Release.key)
    .order_by(validate_instrumented_attribute(Revision.seq).desc())
    .limit(1)
    .correlate_except(Revision)
    .scalar_subquery()
)


# https://github.com/fastapi/sqlmodel/issues/240#issuecomment-2074161775
Release._latest_revision_number = orm.column_property(RELEASE_LATEST_REVISION_NUMBER)
