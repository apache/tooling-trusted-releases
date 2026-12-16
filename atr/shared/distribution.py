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

import base64
import binascii
import datetime
import enum
import json
import re
import urllib.parse
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Sequence

import aiohttp
import pydantic

import atr.db as db
import atr.form as form
import atr.htm as htm
import atr.metadata as metadata
import atr.models.args as args
import atr.models.basic as basic
import atr.models.distribution as distribution
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage.outcome as outcome
import atr.util as util

# async def __json_from_maven_cdn(
#     self, api_url: str, group_id: str, artifact_id: str, version: str
# ) -> outcome.Outcome[models.basic.JSON]:
#     import datetime
#
#     try:
#         async with util.create_secure_session() as session:
#             async with session.get(api_url) as response:
#                 response.raise_for_status()
#
#         # Use current time as timestamp since we're just validating the package exists
#         timestamp_ms = int(datetime.datetime.now(datetime.UTC).timestamp() * 1000)
#
#         # Convert to dict matching MavenResponse structure
#         result_dict = {
#             "response": {
#                 "start": 0,
#                 "docs": [
#                     {
#                         "g": group_id,
#                         "a": artifact_id,
#                         "v": version,
#                         "timestamp": timestamp_ms,
#                     }
#                 ],
#             }
#         }
#         result = models.basic.as_json(result_dict)
#         return outcome.Result(result)
#     except aiohttp.ClientError as e:
#         return outcome.Error(e)


_MAVEN_CENTRAL_HOST: Final = "repo1.maven.org"
_MAVEN_CENTRAL_USER_AGENT: Final = (
    f"ATR/{metadata.version} (https://releases.apache.org; mailto:dev@tooling.apache.org)"
)
_NEXUS_HOST: Final = "repository.apache.org"
_NEXUS_SERVICE_URL: Final = f"https://{_NEXUS_HOST}/service/local"
# Repositories every project shares, which are not one release's staging
_NEXUS_SHARED_REPOSITORIES: Final = frozenset({"attic", "public", "releases", "snapshots", "staging"})
_NEXUS_STAGING_PATH: Final = re.compile(r"^/content/repositories/([A-Za-z0-9][A-Za-z0-9._-]*)(?:/.*)?$")
# The search returns this many files a page, and a release as large as Camel's has about 2,000
_NEXUS_SEARCH_PAGE: Final = 200
_NEXUS_SEARCH_PAGES: Final = 100
_REPOSITORY_SEARCH_URL: Final = f"{_NEXUS_SERVICE_URL}/lucene/search"
_SAFE_URL_SCHEMES: Final = frozenset({"http", "https"})
_TIMEOUT: Final = aiohttp.ClientTimeout(total=60, connect=10)
CHECKS_HELD_MESSAGE: Final = (
    "This is an expedited security release, and is embargoed. ATR does not look for or record its"
    " third-party distributions until the release is published to SVN dist, as looking them up would"
    " reveal the version to those platforms."
)
STAGING_REPOSITORY_OPEN: Final = "The staging repository {url} is still open. Close it before recording it."
CHECKSUM_HELP: Final = (
    "Optional. The algorithm, a colon and the hex digest, such as sha256:9f86d081... ATR"
    " will match this against the published package."
)
OWNER_NAMESPACE_HELP: Final = (
    "For Maven Central, the groupId, such as org.apache.maven, which you can check on search.maven.org. "
    "For other platforms, the npm scope, Docker Hub namespace or Artifact Hub repository."
)
# What the namespace and package fields are called on each platform, and the help under the namespace.
# The forms show the general wording above until distribution-platform-fields.js applies these
_PLATFORM_FIELD_WORDING: Final[dict[sql.DistributionPlatform, tuple[str, str, str]]] = {
    sql.DistributionPlatform.ARTIFACT_HUB: ("Repository", "The repository's name on Artifact Hub.", "Chart"),
    sql.DistributionPlatform.DOCKER_HUB: ("Namespace", "Such as apache. Leave empty for library.", "Repository"),
    sql.DistributionPlatform.MAVEN: (
        "groupId",
        "Such as org.apache.maven. You can check it on search.maven.org.",
        "artifactId",
    ),
    sql.DistributionPlatform.NPM: ("", "", "Package"),
    sql.DistributionPlatform.NPM_SCOPED: ("Scope", "Without the @.", "Package"),
    sql.DistributionPlatform.PYPI: ("", "", "Package"),
}


class DistributionError(RuntimeError): ...


class PlatformNotStageableError(DistributionError):
    """The chosen platform can't be staged - it's a user-input problem, not a server fault."""


# The platforms we currently know how to stage. Single source of truth for both the
# _template_url guard and the staging form's platform filter, so the two can't drift.
STAGEABLE_PLATFORMS: Final[frozenset[sql.DistributionPlatform]] = frozenset(
    {
        sql.DistributionPlatform.ARTIFACT_HUB,
        sql.DistributionPlatform.PYPI,
        sql.DistributionPlatform.MAVEN,
    }
)


class DistributionPlatform(enum.Enum):
    """Wrapper enum for distribution platforms."""

    ARTIFACT_HUB = "Artifact Hub"
    DOCKER_HUB = "Docker Hub"
    MAVEN = "Maven Central"
    NPM = "npm"
    NPM_SCOPED = "npm (scoped)"
    PYPI = "PyPI"

    def to_sql(self) -> sql.DistributionPlatform:
        """Convert to SQL enum."""
        match self:
            case DistributionPlatform.ARTIFACT_HUB:
                return sql.DistributionPlatform.ARTIFACT_HUB
            case DistributionPlatform.DOCKER_HUB:
                return sql.DistributionPlatform.DOCKER_HUB
            case DistributionPlatform.MAVEN:
                return sql.DistributionPlatform.MAVEN
            case DistributionPlatform.NPM:
                return sql.DistributionPlatform.NPM
            case DistributionPlatform.NPM_SCOPED:
                return sql.DistributionPlatform.NPM_SCOPED
            case DistributionPlatform.PYPI:
                return sql.DistributionPlatform.PYPI

    @classmethod
    def from_sql(cls, platform: sql.DistributionPlatform) -> DistributionPlatform:
        """Convert from SQL enum."""
        match platform:
            case sql.DistributionPlatform.ARTIFACT_HUB:
                return cls.ARTIFACT_HUB
            case sql.DistributionPlatform.DOCKER_HUB:
                return cls.DOCKER_HUB
            case sql.DistributionPlatform.MAVEN:
                return cls.MAVEN
            case sql.DistributionPlatform.NPM:
                return cls.NPM
            case sql.DistributionPlatform.NPM_SCOPED:
                return cls.NPM_SCOPED
            case sql.DistributionPlatform.PYPI:
                return cls.PYPI


class ChangeVersionForm(form.Form):
    platform: form.Enum[DistributionPlatform] = form.label("Platform", widget=form.Widget.HIDDEN)
    owner_namespace: str = form.label("Owner namespace", widget=form.Widget.HIDDEN)
    package: str = form.label("Package", widget=form.Widget.HIDDEN)
    version: str = form.label("Version", widget=form.Widget.HIDDEN)
    new_version: str = form.label("Version", required=True)


class DeleteForm(form.Form):
    release_key: safe.ReleaseKey = form.label("Release name", widget=form.Widget.HIDDEN)
    platform: form.Enum[DistributionPlatform] = form.label("Platform", widget=form.Widget.HIDDEN)
    owner_namespace: str = form.label("Owner namespace", widget=form.Widget.HIDDEN)
    package: str = form.label("Package", widget=form.Widget.HIDDEN)
    version: str = form.label("Version", widget=form.Widget.HIDDEN)


class DistributionAutomateForm(form.Form):
    platform: form.Enum[DistributionPlatform] = form.label(
        "Platform", widget=form.Widget.SELECT, enum_filter_include=[DistributionPlatform.MAVEN.value]
    )
    owner_namespace: safe.OptionalOwnerNamespace = form.label(
        "Owner or namespace",
        OWNER_NAMESPACE_HELP,
    )
    package: safe.PackageName = form.label("Package", required=True)
    version: safe.VersionKey = form.label("Version", required=True)
    details: form.Bool = form.label(
        "Include details",
        "Include the details of the distribution in the response",
    )

    @pydantic.model_validator(mode="after")
    def validate_owner_namespace(self) -> DistributionAutomateForm:
        sql_platform = self.platform.to_sql()  # type: ignore[attr-defined]
        default_owner_namespace = sql_platform.value.default_owner_namespace

        if default_owner_namespace and (not self.owner_namespace):
            self.owner_namespace = default_owner_namespace

        util.validate_distribution_owner_namespace(sql_platform, self.owner_namespace)

        return self


class DistributionRecordForm(form.Form):
    platform: form.Enum[DistributionPlatform] = form.label("Platform", widget=form.Widget.SELECT)
    owner_namespace: safe.OptionalOwnerNamespace = form.label(
        "Owner or namespace",
        OWNER_NAMESPACE_HELP,
    )
    package: safe.PackageName = form.label("Package", required=True)
    version: safe.VersionKey = form.label("Version", required=True)
    checksum: safe.OptionalChecksum = form.label("Checksum", CHECKSUM_HELP)
    details: form.Bool = form.label(
        "Include details",
        "Include the details of the distribution in the response",
    )

    @pydantic.model_validator(mode="after")
    def validate_owner_namespace(self) -> DistributionRecordForm:
        sql_platform = self.platform.to_sql()  # type: ignore[attr-defined]
        default_owner_namespace = sql_platform.value.default_owner_namespace

        if default_owner_namespace and (not self.owner_namespace):
            self.owner_namespace = default_owner_namespace

        util.validate_distribution_owner_namespace(sql_platform, self.owner_namespace)

        return self


class IgnoreForm(form.Form):
    platform: form.Enum[DistributionPlatform] = form.label("Platform", widget=form.Widget.HIDDEN)
    owner_namespace: str = form.label("Owner namespace", widget=form.Widget.HIDDEN)
    package: str = form.label("Package", widget=form.Widget.HIDDEN)
    version: str = form.label("Version", widget=form.Widget.HIDDEN)
    reason: str = form.label("Reason", required=True)


class StagingRepositoryForm(form.Form):
    repositories: str = form.label(
        "Staging repository",
        "The address of a closed staging repository on repository.apache.org, such as"
        " https://repository.apache.org/content/repositories/maven-1234. If the release is staged in"
        " more than one, put each on its own line.",
        widget=form.Widget.TEXTAREA,
        required=True,
    )

    @property
    def urls(self) -> list[str]:
        return [line.strip() for line in self.repositories.splitlines() if line.strip()]


class UnignoreForm(form.Form):
    platform: form.Enum[DistributionPlatform] = form.label("Platform", widget=form.Widget.HIDDEN)
    owner_namespace: str = form.label("Owner namespace", widget=form.Widget.HIDDEN)
    package: str = form.label("Package", widget=form.Widget.HIDDEN)
    version: str = form.label("Version", widget=form.Widget.HIDDEN)


def distribution_checksums(
    platform: sql.DistributionPlatform,
    data: basic.JSON,
    version_key: safe.VersionKey,
) -> set[str]:
    """The checksums the platform publishes for the version, each as algorithm:hex."""
    version = str(version_key)
    match platform:
        case sql.DistributionPlatform.ARTIFACT_HUB:
            digest = distribution.ArtifactHubResponse.model_validate(data).digest
            return {f"sha256:{digest.lower().removeprefix('sha256:')}"} if digest else set()
        case sql.DistributionPlatform.DOCKER_HUB:
            docker = distribution.DockerResponse.model_validate(data)
            digests = [docker.digest, *(image.digest for image in docker.images)]
            return {digest.lower() for digest in digests if digest}
        case sql.DistributionPlatform.NPM | sql.DistributionPlatform.NPM_SCOPED:
            versions = distribution.NpmResponse.model_validate(data).versions
            # Versions can be in the form "1.2.3" or "v1.2.3", as for the upload date
            if not (found := versions.get(version) or versions.get(f"v{version}")):
                return set()
            checksums = _integrity_checksums(found.dist.integrity or "")
            if found.dist.shasum:
                checksums.add(f"sha1:{found.dist.shasum.lower()}")
            return checksums
        case sql.DistributionPlatform.MAVEN | sql.DistributionPlatform.PYPI:
            return set()


def distribution_upload_date(  # noqa: C901
    platform: sql.DistributionPlatform,
    data: basic.JSON,
    version_key: safe.VersionKey,
) -> datetime.datetime | None:
    version = str(version_key)
    match platform:
        case sql.DistributionPlatform.ARTIFACT_HUB:
            if not (versions := distribution.ArtifactHubResponse.model_validate(data).available_versions):
                return None
            return datetime.datetime.fromtimestamp(versions[0].ts, tz=datetime.UTC)
        case sql.DistributionPlatform.DOCKER_HUB:
            if not (pushed_at := distribution.DockerResponse.model_validate(data).tag_last_pushed):
                return None
            return datetime.datetime.fromisoformat(pushed_at)
        # case models.sql.DistributionPlatform.GITHUB:
        #     if not (published_at := GitHubResponse.model_validate(data).published_at):
        #         return None
        #     return datetime.datetime.fromisoformat(published_at.rstrip("Z"))
        case sql.DistributionPlatform.MAVEN:
            m = distribution.MavenResponse.model_validate(data)
            docs = m.response.docs
            if not docs:
                return None
            timestamp = docs[0].timestamp
            if not timestamp:
                return None
            return datetime.datetime.fromtimestamp(timestamp / 1000, tz=datetime.UTC)
        case sql.DistributionPlatform.NPM | sql.DistributionPlatform.NPM_SCOPED:
            if not (times := distribution.NpmResponse.model_validate(data).time):
                return None
            # Versions can be in the form "1.2.3" or "v1.2.3", so we check for both
            if not (upload_time := times.get(version) or times.get(f"v{version}")):
                return None
            return datetime.datetime.fromisoformat(upload_time)
        case sql.DistributionPlatform.PYPI:
            if not (urls := distribution.PyPIResponse.model_validate(data).urls):
                return None
            if not (upload_time := urls[0].upload_time_iso_8601):
                return None
            return datetime.datetime.fromisoformat(upload_time)
    raise NotImplementedError(f"Platform {platform.name} is not yet supported")


def distribution_web_url(  # noqa: C901
    platform: sql.DistributionPlatform,
    data: basic.JSON,
    version: safe.VersionKey,
) -> str | None:
    match platform:
        case sql.DistributionPlatform.ARTIFACT_HUB:
            ah = distribution.ArtifactHubResponse.model_validate(data)
            repo_name = ah.repository.name if ah.repository else None
            pkg_name = ah.name
            ver = ah.version
            if repo_name and pkg_name:
                if ver:
                    return f"https://artifacthub.io/packages/helm/{repo_name}/{pkg_name}/{ver}"
                return f"https://artifacthub.io/packages/helm/{repo_name}/{pkg_name}/{version!s}"
            if ah.home_url:
                return _validate_url_protocol(ah.home_url)
            for link in ah.links:
                if link.url:
                    return _validate_url_protocol(link.url)
            return None
        case sql.DistributionPlatform.DOCKER_HUB:
            # The best we can do on Docker Hub is:
            # f"https://hub.docker.com/_/{package}"
            return None
        # case models.sql.DistributionPlatform.GITHUB:
        #     gh = GitHubResponse.model_validate(data)
        #     return gh.html_url
        case sql.DistributionPlatform.MAVEN:
            return None
        case sql.DistributionPlatform.NPM:
            nr = distribution.NpmResponse.model_validate(data)
            # return nr.homepage
            return f"https://www.npmjs.com/package/{nr.name}/v/{version!s}"
        case sql.DistributionPlatform.NPM_SCOPED:
            nr = distribution.NpmResponse.model_validate(data)
            # TODO: This is not correct
            return _validate_url_protocol(nr.homepage) if nr.homepage else None
        case sql.DistributionPlatform.PYPI:
            info = distribution.PyPIResponse.model_validate(data).info
            url = info.release_url or info.project_url
            return _validate_url_protocol(url) if url else None
    raise NotImplementedError(f"Platform {platform.name} is not yet supported")


def expected_from_latest_release(
    recorded: Sequence[sql.Distribution], expected: Sequence[sql.ExpectedDistribution]
) -> tuple[sql.Release | None, list[sql.ExpectedDistribution]]:
    """The latest release with found distributions, and which of them could be added as expected."""
    found = [row for row in recorded if row.is_found]
    if not found:
        return None, []
    latest = max((row.release for row in found), key=lambda release: release.created)
    listed = {(row.platform, row.owner_namespace, row.package, row.version_for(latest.version)) for row in expected}
    missing = []
    for row in found:
        if row.release_key != latest.key:
            continue
        if (row.platform, row.owner_namespace, row.package, row.version) in listed:
            continue
        # If the versions differ we can't tell the pattern, so the package is left to be added by hand
        if row.version != latest.version:
            continue
        missing.append(
            sql.ExpectedDistribution(
                project_key=latest.project_key,
                platform=row.platform,
                owner_namespace=row.owner_namespace,
                package=row.package,
            )
        )
    return latest, missing


def get_api_url(dd: distribution.Data, staging: bool | None = None):
    namespace = str(dd.owner_namespace) if dd.owner_namespace else None
    template_url = _template_url(dd, staging)
    package = urllib.parse.quote(str(dd.package))
    version = urllib.parse.quote(str(dd.version))
    api_url = template_url.format(
        owner_namespace=namespace,
        package=package,
        version=version,
    )
    if dd.platform == sql.DistributionPlatform.MAVEN:
        # We do this here because the CDNs break the namespace up into a / delimited URL
        owner = (namespace or "").replace(".", "/")
        api_url = template_url.format(
            owner_namespace=owner,
            package=package,
            version=version,
        )
    return api_url


def html_platform_fields() -> htm.Element:
    # Read by distribution-platform-fields.js, to show each platform's own fields and names for them
    return htm.div(id="distribution-platforms", data_fields=json.dumps(platform_fields()))


def html_submitted_values_table(block: htm.Block, dd: distribution.Data) -> None:
    namespace = str(dd.owner_namespace) if dd.owner_namespace else "-"
    tbody = htm.tbody[
        html_tr("Platform", dd.platform.name),
        html_tr("Owner or namespace", namespace),
        html_tr("Package", str(dd.package)),
        html_tr("Version", str(dd.version)),
    ]
    block.table(".table.table-striped.table-bordered")[tbody]


def html_tr(label: str, value: str) -> htm.Element:
    return htm.tr[htm.th[label], htm.td[value]]


def html_tr_a(label: str, value: str | None) -> htm.Element:
    safe_url = _validate_url_protocol(value) if value else None
    return htm.tr[htm.th[label], htm.td[htm.a(href=safe_url)[value] if safe_url else (value or "-")]]


async def json_from_distribution_platform(
    api_url: str, platform: sql.DistributionPlatform, version_key: safe.VersionKey
) -> outcome.Outcome[basic.JSON]:
    version = str(version_key)
    try:
        async with util.create_secure_session(timeout=_TIMEOUT) as session:
            async with session.get(api_url) as response:
                response.raise_for_status()
                response_json = await response.json()
        result = basic.as_json(response_json)
    except aiohttp.ClientError as e:
        return outcome.Error(e)
    match platform:
        case sql.DistributionPlatform.NPM | sql.DistributionPlatform.NPM_SCOPED:
            if version not in distribution.NpmResponse.model_validate(result).time:
                e = DistributionError(f"Version '{version}' not found")
                return outcome.Error(e)
    return outcome.Result(result)


async def json_from_maven_xml(api_url: str, version_key: safe.VersionKey) -> outcome.Outcome[basic.JSON]:
    import datetime

    import defusedxml.ElementTree as ElementTree

    version = str(version_key)
    try:
        async with util.create_secure_session(timeout=_TIMEOUT) as session:
            async with session.get(api_url, headers=_maven_central_headers(api_url)) as response:
                response.raise_for_status()
                xml_text = await response.text()

        # Parse the XML
        root = ElementTree.fromstring(xml_text)

        # Extract versioning info
        group = root.find("groupId")
        artifact = root.find("artifactId")
        versioning = root.find("versioning")
        if versioning is None:
            e = DistributionError("No versioning element found in Maven metadata")
            return outcome.Error(e)

        # Get lastUpdated timestamp (format: yyyyMMddHHmmss)
        last_updated_elem = versioning.find("lastUpdated")
        if (last_updated_elem is None) or (not last_updated_elem.text):
            e = DistributionError("No lastUpdated timestamp found in Maven metadata")
            return outcome.Error(e)

        # Convert lastUpdated string to Unix timestamp in milliseconds
        last_updated_str = last_updated_elem.text
        dt = datetime.datetime.strptime(last_updated_str, "%Y%m%d%H%M%S")
        dt = dt.replace(tzinfo=datetime.UTC)
        timestamp_ms = int(dt.timestamp() * 1000)

        # Verify the version exists
        versions_elem = versioning.find("versions")
        if versions_elem is not None:
            versions = [v.text for v in versions_elem.findall("version") if v.text]
            if version not in versions:
                e = DistributionError(f"Version '{version}' not found in Maven metadata")
                return outcome.Error(e)

        # Convert to dict matching MavenResponse structure
        result_dict = {
            "response": {
                "start": 0,
                "docs": [
                    {
                        "g": group.text if (group is not None) else "",
                        "a": artifact.text if (artifact is not None) else "",
                        "v": version,
                        "timestamp": timestamp_ms,
                    }
                ],
            }
        }
        result = basic.as_json(result_dict)
        return outcome.Result(result)
    except (aiohttp.ClientError, DistributionError) as e:
        return outcome.Error(e)
    except ElementTree.ParseError as e:
        return outcome.Error(RuntimeError(f"Failed to parse Maven XML: {e}"))


async def maven_packages_from_repository(group_id: str, version: str) -> list[tuple[str, str]]:
    """The (groupId, artifactId) pairs that repository.apache.org holds at a version.

    A groupId ending in * also matches its subgroups.
    """
    query = urllib.parse.urlencode({"g": group_id, "v": version})
    try:
        async with util.create_secure_session(timeout=_TIMEOUT) as session:
            async with session.get(
                f"{_REPOSITORY_SEARCH_URL}?{query}", headers={"Accept": "application/json"}
            ) as response:
                response.raise_for_status()
                body = await response.json()
    except (aiohttp.ClientError, TimeoutError) as e:
        raise DistributionError(f"Could not search repository.apache.org: {e}") from e
    except ValueError as e:
        raise DistributionError(f"repository.apache.org did not return JSON: {e}") from e
    try:
        found = distribution.RepositorySearchResponse.model_validate(body)
    except pydantic.ValidationError as e:
        raise DistributionError(f"Unexpected response from repository.apache.org: {e}") from e
    # A collapsed search lists only the latest version of each artifact
    if found.too_many_results or found.collapsed:
        raise DistributionError("repository.apache.org found too many artifacts. Try a narrower groupId.")
    # The search is not documented to match versions exactly, so they are filtered again here
    pairs = {(artifact.group_id, artifact.artifact_id) for artifact in found.data if artifact.version == version}
    return sorted(pairs)


def outstanding_message(distributions: Sequence[sql.Distribution]) -> str:
    """The message shown while distributions are outstanding, or an empty string."""
    outstanding = sum(1 for row in distributions if row.is_outstanding)
    if outstanding == 0:
        return ""
    noun = util.plural(outstanding, "distribution", include_count=True)
    verb = "is" if (outstanding == 1) else "are"
    return f"This release cannot be announced until {noun} {verb} found or ignored."


def platform_fields() -> dict[str, dict[str, str | bool | None]]:
    """What each platform, as the forms name it, calls its fields, and whether ATR compares a checksum on it.

    A namespace of None has no field.
    """
    fields: dict[str, dict[str, str | bool | None]] = {}
    for platform in sql.DistributionPlatform:
        namespace, namespace_help, package = _PLATFORM_FIELD_WORDING[platform]
        has_namespace = platform.value.requires_owner_namespace or bool(platform.value.default_owner_namespace)
        fields[DistributionPlatform.from_sql(platform).value] = {
            "namespace": namespace if has_namespace else None,
            "namespace_help": namespace_help,
            "package": package,
            "checksum": platform.value.has_checksum,
        }
    return fields


def release_rows(distributions: Sequence[sql.Distribution]) -> list[sql.Distribution]:
    """The distributions a release in finish is waiting on or has, which leaves out a staging record."""
    return [row for row in distributions if not (row.staging and (row.status == sql.DistributionStatus.FOUND))]


async def release_validated(
    project: safe.ProjectKey,
    version: safe.VersionKey,
    committee: bool = False,
    staging: bool | None = None,
    release_policy: bool = False,
) -> sql.Release:
    match staging:
        case True:
            phase = {sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}
        case False:
            phase = {sql.ReleasePhase.RELEASE_PREVIEW}
        case None:
            phase = {sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT, sql.ReleasePhase.RELEASE_PREVIEW}
    async with db.session() as data:
        release = await data.release(
            project_key=str(project),
            version=str(version),
            _committee=committee,
            _release_policy=release_policy,
        ).demand(RuntimeError(f"Release {project!s} {version!s} not found"))
        if release.phase not in phase:
            raise RuntimeError(f"Release {project!s} {version!s} is not in {phase}")
        # if not release.project.is_active:
        #     raise RuntimeError(f"Project {project} is not active")
    return release


async def release_validated_and_committee(
    project: safe.ProjectKey, version: safe.VersionKey, *, staging: bool | None = None, release_policy: bool = False
) -> tuple[sql.Release, sql.Committee]:
    release = await release_validated(project, version, committee=True, staging=staging, release_policy=release_policy)
    committee = release.committee
    if committee is None:
        raise RuntimeError(f"Release {project} {version} has no committee")
    return release, committee


def render_distribution_tasks(tasks: Sequence[sql.Task], refresh_url: str) -> htm.Element:
    """Render current and failed distribution tasks."""
    failed_tasks = [
        t for t in tasks if (t.status == sql.TaskStatus.FAILED) or (t.workflow and (t.workflow.status == "failed"))
    ]
    in_progress_tasks = [
        t
        for t in tasks
        if (t.status in [sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE])
        or (t.workflow and (t.workflow.status not in ["completed", "success", "failed"]))
    ]

    block = htm.Block()

    if len(failed_tasks) > 0:
        summary = f"{len(failed_tasks)} distribution{'s' if (len(failed_tasks) != 1) else ''} failed for this release"
        block.append(
            htm.div(".alert.alert-danger.mb-3")[
                htm.h3["Failed distributions"],
                htm.details[
                    htm.summary[summary],
                    htm.div[*[render_task(f) for f in failed_tasks]],
                ],
            ]
        )
    if len(in_progress_tasks) > 0:
        block.append(
            htm.div(".alert.alert-info.mb-3")[
                htm.h3["In-progress distributions"],
                htm.p["One or more automatic distributions are still in-progress:"],
                *[render_task(f) for f in in_progress_tasks],
                htm.a(".btn.btn-success.mt-2", href=refresh_url)["Refresh"],
            ]
        )
    return block.collect()


def render_task(task: sql.Task) -> htm.Element:
    """Render a distribution task's details."""
    workflow_args: args.DistributionWorkflow = args.DistributionWorkflow.model_validate(task.task_args)
    task_date = task.added.strftime("%Y-%m-%d %H:%M:%S")
    task_status = task.status.value
    workflow_status = task.workflow.status if task.workflow else ""
    workflow_message = (
        task.workflow.message if (task.workflow and task.workflow.message) else workflow_status.capitalize()
    )
    if task_status != sql.TaskStatus.COMPLETED:
        return htm.details(".ms-4")[
            htm.summary[f"{task_date} {workflow_args.platform} ({workflow_args.package} {workflow_args.version})"],
            htm.p(".ms-4")[task.error if task.error else task_status.capitalize()],
        ]
    else:
        return htm.details(".ms-4")[
            htm.summary[f"{task_date} {workflow_args.platform} ({workflow_args.package} {workflow_args.version})"],
            *[htm.p(".ms-4")[w] for w in workflow_message.split("\n")],
        ]


async def staged_repository(url: str) -> distribution.StagedRepository:
    """What a staging repository holds, and whether that can still change."""
    parsed = urllib.parse.urlsplit(url.strip())
    if (parsed.scheme == "https") and (parsed.hostname == _NEXUS_HOST):
        return await _nexus_staged_repository(parsed.path)
    raise DistributionError(f"ATR can only read staging repositories on {_NEXUS_HOST}.")


def summary(distributions: Sequence[sql.Distribution]) -> str:
    rows = release_rows(distributions)
    if not rows:
        return "No third-party distributions are recorded for this release."
    found = sum(1 for row in rows if row.status == sql.DistributionStatus.FOUND)
    parts = [f"{found} of {util.plural(len(rows), 'distribution', include_count=True)} found"]
    if staged := sum(1 for row in rows if row.is_outstanding and row.staging):
        parts.append(f"{staged} staged and not yet found")
    if declared := sum(1 for row in rows if row.status == sql.DistributionStatus.DECLARED):
        parts.append(f"{declared} to look for after the vote")
    if not_found := sum(1 for row in rows if row.is_outstanding and (not row.staging)):
        parts.append(f"{not_found} not found")
    if ignored := sum(1 for row in rows if row.status == sql.DistributionStatus.IGNORED):
        parts.append(f"{ignored} ignored")
    return ", ".join(parts) + "."


def _integrity_checksums(integrity: str) -> set[str]:
    # Subresource Integrity is a space separated list of algorithm-base64 pairs
    checksums: set[str] = set()
    for entry in integrity.split():
        algorithm, _, encoded = entry.partition("-")
        try:
            digest = base64.b64decode(encoded.partition("?")[0], validate=True)
        except binascii.Error, ValueError:
            continue
        checksums.add(f"{algorithm.lower()}:{digest.hex()}")
    return checksums


def _maven_central_headers(url: str) -> dict[str, str] | None:
    if urllib.parse.urlsplit(url).hostname != _MAVEN_CENTRAL_HOST:
        return None
    return {"User-Agent": _MAVEN_CENTRAL_USER_AGENT}


async def _nexus_json(path: str, params: dict[str, str] | None = None) -> basic.JSON | None:
    # None if Nexus has nothing at the path
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    try:
        async with util.create_secure_session(timeout=_TIMEOUT) as session:
            async with session.get(
                f"{_NEXUS_SERVICE_URL}{path}{query}", headers={"Accept": "application/json"}
            ) as response:
                if response.status == 404:
                    return None
                response.raise_for_status()
                return await response.json()
    except (aiohttp.ClientError, TimeoutError) as e:
        raise DistributionError(f"Could not read {_NEXUS_HOST}: {e}") from e
    except ValueError as e:
        raise DistributionError(f"{_NEXUS_HOST} did not return JSON: {e}") from e


async def _nexus_staged_artifacts(repository_id: str) -> set[tuple[str, str, str]]:
    root = await _nexus_json(f"/repositories/{repository_id}/index_content/")
    try:
        index = distribution.RepositoryIndexResponse.model_validate(root)
    except pydantic.ValidationError as e:
        raise DistributionError(f"Unexpected response from {_NEXUS_HOST}: {e}") from e
    artifacts: set[tuple[str, str, str]] = set()
    # The search needs a groupId to look for, so each top level name is searched for with and without subgroups
    for node in index.data.children or []:
        for group_id in (node.node_name, f"{node.node_name}.*"):
            artifacts |= await _nexus_staged_artifacts_in_group(repository_id, group_id)
    return artifacts


async def _nexus_staged_artifacts_in_group(repository_id: str, group_id: str) -> set[tuple[str, str, str]]:
    artifacts: set[tuple[str, str, str]] = set()
    for page in range(_NEXUS_SEARCH_PAGES):
        params = {
            "repositoryId": repository_id,
            "g": group_id,
            "from": str(page * _NEXUS_SEARCH_PAGE),
            "count": str(_NEXUS_SEARCH_PAGE),
        }
        try:
            found = distribution.RepositorySearchResponse.model_validate(await _nexus_json("/lucene/search", params))
        except pydantic.ValidationError as e:
            raise DistributionError(f"Unexpected response from {_NEXUS_HOST}: {e}") from e
        if not found.data:
            return artifacts
        artifacts |= {(artifact.group_id, artifact.artifact_id, artifact.version) for artifact in found.data}
    raise DistributionError("This staging repository holds more files than ATR can list.")


async def _nexus_staged_repository(path: str) -> distribution.StagedRepository:
    match = _NEXUS_STAGING_PATH.match(path)
    if (match is None) or (match.group(1) in _NEXUS_SHARED_REPOSITORIES):
        raise DistributionError(
            f"This is not the address of a staging repository. It should look like"
            f" https://{_NEXUS_HOST}/content/repositories/maven-1234"
        )
    repository_id = match.group(1)
    url = f"https://{_NEXUS_HOST}/content/repositories/{repository_id}"
    body = await _nexus_json(f"/repositories/{repository_id}")
    if body is None:
        raise DistributionError(f"The staging repository {repository_id} was not found. It may have been released.")
    try:
        record = distribution.RepositoryRecordResponse.model_validate(body)
    except pydantic.ValidationError as e:
        raise DistributionError(f"Unexpected response from {_NEXUS_HOST}: {e}") from e
    # Closing a staging repository is what makes it read only
    if record.data.write_policy != "READ_ONLY":
        return distribution.StagedRepository(url=url, final=False, packages=[], unrecordable=[])
    packages: list[distribution.StagedPackage] = []
    unrecordable: list[str] = []
    for group_id, artifact_id, version in sorted(await _nexus_staged_artifacts(repository_id)):
        try:
            packages.append(
                distribution.StagedPackage(
                    platform=sql.DistributionPlatform.MAVEN,
                    owner_namespace=safe.OwnerNamespace(group_id),
                    package=safe.PackageName(artifact_id),
                    version=safe.VersionKey(version),
                )
            )
        except ValueError:
            unrecordable.append(f"{group_id}:{artifact_id}:{version}")
    return distribution.StagedRepository(url=url, final=True, packages=packages, unrecordable=unrecordable)


def _template_url(
    dd: distribution.Data,
    staging: bool | None = None,
) -> str:
    if staging is False:
        return dd.platform.value.template_url

    if dd.platform not in STAGEABLE_PLATFORMS:
        raise PlatformNotStageableError("Staging is currently supported only for ArtifactHub, PyPI and Maven Central.")

    template_url = dd.platform.value.template_staging_url
    if template_url is None:
        raise PlatformNotStageableError("This platform does not provide a staging API endpoint.")

    return template_url


def _validate_url_protocol(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in _SAFE_URL_SCHEMES:
        return None
    return url
