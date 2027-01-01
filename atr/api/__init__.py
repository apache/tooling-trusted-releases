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
import contextlib
import datetime
import gc
import hashlib
import os
import pathlib
import tempfile
import time
from collections.abc import Sequence
from typing import Any, Final, Literal

import aiofiles.os
import noisysecrets
import openpgp
import pydantic
import quart
import sqlalchemy
import sqlmodel
import werkzeug.exceptions as exceptions

import atr.attestable as attestable
import atr.blueprints.api as api
import atr.blueprints.api_auth as api_auth
import atr.cle as cle
import atr.config as config
import atr.constants as constants
import atr.construct as construct
import atr.cycles as cycles
import atr.db as db
import atr.db.interaction as interaction
import atr.errors as errors
import atr.jwtoken as jwtoken
import atr.ldap as ldap
import atr.log as log
import atr.models as models
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.unsafe as unsafe
import atr.models.validation as validation
import atr.paths as paths
import atr.pgp as pgp
import atr.principal as principal
import atr.ratelimit as ratelimit
import atr.shared as shared
import atr.shared.catalog as catalog
import atr.storage as storage
import atr.storage.datatypes as datatypes
import atr.storage.outcome as outcome
import atr.tabulate as tabulate
import atr.user as user
import atr.util as util

# FIXME: we need to return the dumped model instead of the actual pydantic class
#        as otherwise pyright will complain about the return type
#        it would work though, see https://github.com/pgjones/quart-schema/issues/91
#        For now, just explicitly dump the model.

# We implicitly have /api/openapi.json

type DictResponse = tuple[dict[str, Any], int]

ROUTES_MODULE: Final[Literal[True]] = True
_EMAIL_VOTE_RESOLVE_PROJECTS: Final[frozenset[str]] = frozenset({"solr-mcp"})
# Per committer per project. A project JWT lasts 5 minutes, so a long upload needs 12 an hour
_TRUSTED_PUBLISHER_EXCHANGE_HOURLY: Final[int] = 100
# Per address, before the token is verified. Loose, as GitHub runners share addresses between projects
_TRUSTED_PUBLISHER_FLOOD_LIMIT: Final[tuple[int, datetime.timedelta]] = (100, datetime.timedelta(hours=1))


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ChecksListResults, 200),
)
async def checks_list(
    _checks_list: Literal["checks/list"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    query_args: models.api.ChecksListQuery,
) -> DictResponse:
    """
    URL: GET /checks/list/<project_key>/<version_key>

    List checks by project and version.

    Checks are only conducted during the compose a draft phase. This endpoint
    only returns the checks for the most recent draft revision. Once a release
    has been promoted to the vote phase or beyond, the checks returned are
    still those for the compose phase.

    Warning: the check results include results for archive members, so there
    may potentially be thousands or results or more.
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    async with db.session() as data:
        release_key = sql.release_key(str(project_key), str(version_key))
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound(f"Release {release_key} not found")
        )
        if release.latest_revision_number is None:
            revision = await attestable.latest_checked_revision_number(project_key, version_key)
        else:
            revision = release.safe_latest_revision_number
        if revision is None:
            raise exceptions.NotFound(f"Release {release_key} has no revision with check results")
        check_results = await interaction.checks_for(release, revision=revision, caller_data=data)

    return models.api.ChecksListResults(
        endpoint="/checks/list",
        checks=check_results[query_args.offset : (query_args.offset + query_args.limit)],
        checks_revision=revision,
        current_phase=release.phase,
        count=len(check_results),
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ChecksListResults, 200),
)
async def checks_list_revision(
    _checks_list: Literal["checks/list"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision: safe.RevisionNumber,
    query_args: models.api.ChecksListQuery,
) -> DictResponse:
    """
    URL: GET /checks/list/<project_key>/<version_key>/<revision>

    List checks by project, version, and revision.

    Checks are only conducted during the compose a draft phase. This endpoint
    only returns the checks for the specified draft revision. Once a release
    has been promoted to the vote phase or beyond, the checks returned are
    still those for the specified revision from the compose phase.

    Warning: the check results include results for archive members, so there
    may potentially be thousands or results or more.
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    async with db.session() as data:
        release_key = sql.release_key(str(project_key), str(version_key))
        release_result = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound(f"Release '{release_key}' does not exist")
        )

        revision_result = await data.revision(release_key=release_result.key, number=str(revision)).get()
        if (revision_result is None) and (not await attestable.load_checks(project_key, version_key, revision)):
            raise exceptions.NotFound(f"Revision '{revision}' does not exist for release '{release_key}'")

        check_results = await interaction.checks_for(release_result, revision=revision, caller_data=data)

    return models.api.ChecksListResults(
        endpoint="/checks/list",
        checks=check_results[query_args.offset : (query_args.offset + query_args.limit)],
        checks_revision=revision,
        current_phase=release_result.phase,
        count=len(check_results),
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ChecksOngoingResults, 200),
)
async def checks_ongoing(
    _checks_ongoing: Literal["checks/ongoing"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision: safe.RevisionNumber | None = None,
) -> DictResponse:
    """
    URL: GET /checks/ongoing/<project_key>/<version_key>[/<revision>]

    Count ongoing checks by project, version, and optionally revision.

    Checks are only conducted during the compose a draft phase. This endpoint
    returns the number of ongoing checks for the specified draft revision if
    present, or the most recent draft revision otherwise. A draft release
    cannot be promoted to the vote phase if checks are still ongoing.
    """
    ongoing_tasks_count, _latest_revision = await interaction.tasks_ongoing_revision(project_key, version_key, revision)
    # TODO: Is there a way to return just an int?
    # The ResponseReturnValue type in quart does not allow int
    # And if we use quart.jsonify, we must return web.QuartResponse which quart_schema tries to validate
    # ResponseValue = Union[
    #     "Response",
    #     "WerkzeugResponse",
    #     bytes,
    #     str,
    #     Mapping[str, Any],  # any jsonify-able dict
    #     list[Any],  # any jsonify-able list
    #     Iterator[bytes],
    #     Iterator[str],
    # ]
    return models.api.ChecksOngoingResults(
        endpoint="/checks/ongoing",
        ongoing=ongoing_tasks_count,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.CatalogProjectResults, 200),
)
async def catalog_project(
    _catalog_project: Literal["catalog/project"],
    project_key: safe.ProjectKey,
) -> DictResponse:
    """
    URL: GET /catalog/project/<project_key>

    The release catalogue for a project as JSON: every catalogued version with
    its artifacts, grouped into cycles for projects that use them.
    """
    async with db.session() as data:
        project = await data.project(key=str(project_key), status=sql.ProjectStatus.ACTIVE).demand(
            exceptions.NotFound(f"Project '{project_key!s}' was not found")
        )
        artifacts = await data.artifact(project_key=project.key, _release=True).all()
        project_cycles = await data.project_cycle(project_key=project.key).all()
        distributions = await data.distribution(project_key=project.key).all()
        ballots = await interaction.published_ballots(data, catalog.voted_releases(artifacts))

    atr_host = config.get().APP_HOST
    assembled = catalog.assemble(
        project.version_method,
        artifacts,
        project_cycles,
        datetime.datetime.now(datetime.UTC),
        atr_host=atr_host,
        distributions=distributions,
        checks_urls=await catalog.checks_page_urls(catalog.checked_releases(artifacts)),
        ballots=ballots,
    )
    return models.api.CatalogProjectResults(
        endpoint="/catalog/project",
        project=project.safe_key,
        cle_url=catalog.cle_project_url(atr_host, project.key),
        versions=assembled.versions,
        cycles=assembled.cycles,
    ).model_dump(mode="json"), 200


@api.typed(auth_scheme=api_auth.Auth.PUBLIC)
async def cle_project(
    _cle_project: Literal["cle/project"],
    project_key: safe.ProjectKey,
) -> DictResponse:
    """
    URL: GET /cle/project/<project_key>

    Generate an ECMA-428 Common Lifecycle Enumeration document covering every
    cycle and release of a project. This is the canonical form per the spec -
    one document per component. The body is the raw CLE document, with no ATR
    envelope, so it can be consumed directly by tooling that expects spec-shaped
    CLE JSON.
    """
    async with db.session() as data:
        project = await data.project(key=str(project_key)).demand(
            exceptions.NotFound(f"Project '{project_key!s}' was not found")
        )
        # Load every release for the project, regardless of phase. LifecycleEvent
        # is the source of truth for what's emitted; releases are only consulted
        # to resolve version strings, and an event can reference a release that
        # has since changed phase (eg backfilled from `released` on a row that's
        # back in preview).
        releases = await data.release(project_key=str(project_key)).all()
        events_stmt = sqlmodel.select(sql.LifecycleEvent).where(sql.LifecycleEvent.project_key == str(project_key))
        events = (await data.execute(events_stmt)).scalars().all()
    return cle.project_document(project, events, releases, now=datetime.datetime.now(datetime.UTC)), 200


@api.typed(auth_scheme=api_auth.Auth.PUBLIC)
async def cle_release(
    _cle_release: Literal["cle/release"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> DictResponse:
    """
    URL: GET /cle/release/<project_key>/<version_key>

    Generate a CLE document filtered to a single release. This is a derived
    view rather than a spec form - the document still has the per-component
    shape ECMA-428 prescribes, but only includes events that touch this
    release: its own released and archived events, plus the lifecycle events
    of the cycle it belongs to.
    """
    via = sql.validate_instrumented_attribute
    async with db.session() as data:
        release_obj = await data.release(
            project_key=str(project_key),
            version=str(version_key),
            _cycle=True,
        ).demand(exceptions.NotFound(f"Release '{project_key!s}-{version_key!s}' was not found"))
        if release_obj.phase != sql.ReleasePhase.RELEASE:
            raise exceptions.NotFound(f"Release '{project_key!s}-{version_key!s}' is not released")
        # Events touching this release: its own version-scoped events plus the
        # cycle-scoped events for its cycle. Cycle-scoped events have null
        # version_key.
        events_stmt = sqlmodel.select(sql.LifecycleEvent).where(
            (via(sql.LifecycleEvent.version_key) == release_obj.key)
            | (
                via(sql.LifecycleEvent.version_key).is_(None)
                & (via(sql.LifecycleEvent.cycle_key) == release_obj.cycle_key)
            )
        )
        events = (await data.execute(events_stmt)).scalars().all()
    return cle.release_document(
        release_obj.project,
        release_obj,
        events,
        now=datetime.datetime.now(datetime.UTC),
    ), 200


@api.typed(
    auth_scheme=api_auth.Auth.CLIENT_LOGIN,
    response=(models.api.ClientLoginResults, 200),
    rate_limit=(20, datetime.timedelta(hours=1)),
)
async def client_login(
    _client_login: Literal["client/login"],
    data: models.api.ClientLoginArgs,
) -> DictResponse:
    """
    URL: POST /client/login

    Complete a sign in by the command line client.

    The client begins by sending the user's browser to /tokens/client, where the
    user signs in to ATR and approves. The browser then carries a one-time code
    to the client, which exchanges it here, together with the PKCE verifier
    whose challenge it sent at the start. The response has a new PAT and a JWT
    issued from it. The code is valid for two minutes and for one attempt.

    A client that was already signed in sends the PAT it was using as
    "replaces". ATR revokes that PAT if an earlier sign in of this kind made it.
    """
    # Expects {"code": "one-time-code", "verifier": "pkce-verifier", "replaces": "old-pat-token" or absent}
    # Returns {"asfuid": "uid", "pat": "pat-token", "jwt": "jwt-token", "expires": 1713547200}
    client_ip = quart.request.remote_addr
    # audit_guidance the caller has no session and no token: the code proves that the user approved this
    # sign in from an authenticated session, and the verifier that the caller is the client which asked for it
    async with storage.write(None) as write:
        wagp = write.as_general_public()
        asf_uid = await wagp.tokens.client_login_redeem(data.code, data.verifier)
    log.set_asf_uid(asf_uid)

    plaintext = noisysecrets.create(shared.tokens.PAT_NOISY_SECRET_DOMAIN).decode("ascii")
    created = datetime.datetime.now(datetime.UTC)
    expires = created + datetime.timedelta(days=shared.tokens.PAT_EXPIRY_DAYS)
    label = shared.tokens.client_login_pat_label(created)
    async with storage.write(asf_uid) as write:
        wafc = write.as_foundation_committer()
        token = await wafc.tokens.client_login_issue(plaintext, created, expires, label, client_ip, data.replaces)

    return models.api.ClientLoginResults(
        endpoint="/client/login",
        asfuid=asf_uid,
        pat=plaintext,
        jwt=token.jwt,
        expires=token.expires,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.CommitteeGetResults, 200),
)
async def committee_get(
    _committee_get: Literal["committee/get"],
    name: safe.CommitteeKey,
) -> DictResponse:
    """
    URL: GET /committee/get/<name>

    Get a committee by name.

    The name of the committee is the name without any prefixes or suffixes such
    as "Apache" or "PMC", in lower case, and with hyphens instead of spaces.
    The Apache Simple Example PMC, for example, would have the name
    "simple-example".
    """
    async with db.session() as data:
        committee = await data.committee(key=str(name)).demand(
            exceptions.NotFound(f"Committee '{name!s}' was not found")
        )
    return models.api.CommitteeGetResults(
        endpoint="/committee/get",
        committee=committee,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.CommitteeKeysResults, 200),
)
async def committee_keys(
    _committee_keys: Literal["committee/keys"],
    name: safe.CommitteeKey,
) -> DictResponse:
    """
    URL: GET /committee/keys/<name>

    List public OpenPGP keys by committee name.

    The name of the committee is the name without any prefixes or suffixes such
    as "Apache" or "PMC", in lower case, and with hyphens instead of spaces.
    The Apache Simple Example PMC, for example, would have the name
    "simple-example".
    """
    async with db.session() as data:
        committee = await data.committee(key=str(name), _signing_certificates=True).demand(
            exceptions.NotFound(f"Committee '{name!s}' was not found")
        )
    return models.api.CommitteeKeysResults(
        endpoint="/committee/keys",
        keys=[_key_for_response(key) for key in committee.signing_certificates],
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.CommitteeProjectsResults, 200),
)
async def committee_projects(
    _committee_projects: Literal["committee/projects"],
    name: safe.CommitteeKey,
) -> DictResponse:
    """
    URL: GET /committee/projects/<name>

    List projects by committee name.

    The name of the committee is the name without any prefixes or suffixes such
    as "Apache" or "PMC", in lower case, and with hyphens instead of spaces.
    The Apache Simple Example PMC, for example, would have the name
    "simple-example".
    """
    async with db.session() as data:
        committee = await data.committee(key=str(name), _projects=True).demand(
            exceptions.NotFound(f"Committee '{name!s}' was not found")
        )
    return models.api.CommitteeProjectsResults(
        endpoint="/committee/projects",
        projects=committee.projects,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.CommitteesListResults, 200),
)
async def committees_list(
    _committees_list: Literal["committees/list"],
    query_args: models.api.CommitteesListQuery,
) -> DictResponse:
    """
    URL: GET /committees/list

    List committees.

    The list of committees is returned in no particular order.
    """
    async with db.session() as data:
        query = data.committee() if query_args.retired else data.committee(is_archived=False)
        committees = await query.all()
    return models.api.CommitteesListResults(
        endpoint="/committees/list",
        committees=committees,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BODY_OIDC,
    response=(models.api.DistributeSshRegisterResults, 200),
    rate_limit=_TRUSTED_PUBLISHER_FLOOD_LIMIT,
)
async def distribute_ssh_register(
    _distribute_ssh_register: Literal["distribute/ssh/register"],
    data: models.api.DistributeSshRegisterArgs,
) -> DictResponse:
    """
    URL: POST /distribute/ssh/register

    Register an SSH key sent with a corroborating GitHub OIDC token,
    validating the requested release is in the correct phase.
    """
    if util.contains_private_key_text(data.ssh_key):
        vars(data)["ssh_key"] = ""
        gc.collect()
        raise exceptions.BadRequest(util.PRIVATE_KEY_UPLOAD_WARNING)
    ctx = api.auth.trusted_publisher_context()
    project, release = await interaction.trusted_release_for_payload(
        ctx.asf_uid,
        data.asf_uid,
        interaction.TrustedProjectPhase(data.phase),
        data.project_key,
        data.version,
    )
    asf_uid = data.asf_uid
    payload = ctx.payload
    # Validate that the task ID passed exists and was started by the UID asserted
    async with db.session() as _data:
        await _data.task(id=int(data.task_id), asf_uid=data.asf_uid).demand(exceptions.NotFound("Task not found"))
    await interaction.trusted_workflow_run(payload, int(data.task_id), data.project_key)
    await _trusted_publisher_rate_limit("distribute/ssh/register", release.safe_project_key, asf_uid)
    async with storage.write_as_committee_member(util.unwrap(project.committee).key, asf_uid) as wacm:
        fingerprint, expires = await wacm.ssh.add_workflow_key(
            payload.actor,
            payload.actor_id,
            release.safe_project_key,
            data.ssh_key,
            payload,
        )

    return models.api.DistributeSshRegisterResults(
        endpoint="/distribute/ssh/register",
        fingerprint=fingerprint,
        project=release.safe_project_key,
        expires=expires,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.DistributionListResults, 200),
)
async def distribution_list(
    _distribution_list: Literal["distribution/list"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> DictResponse:
    """
    URL: GET /distribution/list/<project_key>/<version_key>

    List recorded distributions for a release.
    """
    async with db.session() as data:
        release_key = sql.release_key(str(project_key), str(version_key))
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound(f"Release {release_key} not found")
        )
        distributions = await data.distribution(release_key=release.key).all()
    entries = [
        models.api.DistributionListEntry(
            platform=dist.platform.name,
            owner_namespace=dist.owner_namespace,
            package=dist.package,
            version=dist.version,
            checksum=dist.checksum,
            staging=dist.staging,
            pending=dist.status in (sql.DistributionStatus.CHECKING, sql.DistributionStatus.DECLARED),
            upload_date=dist.upload_date,
            api_url=dist.api_url,
            web_url=dist.web_url,
        )
        for dist in distributions
        if dist.status != sql.DistributionStatus.IGNORED
    ]
    return models.api.DistributionListResults(
        endpoint="/distribution/list",
        distributions=entries,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.DistributionRecordResults, 200),
)
async def distribution_record(
    _distribution_record: Literal["distribution/record"],
    data: models.api.DistributionRecordArgs,
) -> DictResponse:
    """
    URL: POST /distribution/record

    Record a manual distribution.
    """
    asf_uid = _jwt_asf_uid()
    util.validate_distribution_owner_namespace(data.platform, data.distribution_owner_namespace)
    async with db.session() as db_data:
        release = await db_data.release(
            project_key=str(data.project),
            version=str(data.version),
        ).get()
    if (release is None) or user.embargo_denies(release, asf_uid, is_member=False):
        raise exceptions.NotFound(f"Release {data.project!s} {data.version!s} not found")
    dd = models.distribution.Data(
        platform=data.platform,
        owner_namespace=data.distribution_owner_namespace,
        package=data.distribution_package,
        version=data.distribution_version,
        details=data.details,
        checksum=data.distribution_checksum,
    )
    async with storage.write_as_project_release_manager(data.project, asf_uid) as warm:
        _dist, _added, metadata = await warm.distributions.record_from_data(
            release.safe_key,
            data.staging,
            dd,
        )
        # ATR records a staging distribution without looking for it where it can't see the platform's staging
        looked_for = (not data.staging) or (data.platform in shared.distribution.STAGEABLE_PLATFORMS)
        if looked_for and (metadata is None):
            raise exceptions.FailedDependency("Distribution could not be found, ATR will retry this automatically")

    return models.api.DistributionRecordResults(
        endpoint="/distribution/record",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(auth_scheme=api_auth.Auth.BODY_OIDC, response=(models.api.DistributionRecordFromWorkflowResults, 200))
async def distribution_record_from_workflow(
    _distribute_record_from_workflow: Literal["distribute/record_from_workflow"],
    data: models.api.DistributionRecordFromWorkflowArgs,
) -> DictResponse:
    """
    URL: POST /distribute/record_from_workflow

    Record the result of an automated distribution from the GH tooling-actions workflow.
    Validates the caller is a Github workflow, triggered by ATR itself
    """

    ctx = api.auth.trusted_publisher_context()
    _project, release = await interaction.trusted_release_for_payload(
        ctx.asf_uid,
        data.asf_uid,
        interaction.TrustedProjectPhase(data.phase),
        data.project,
        data.version,
    )
    # Validate that the task ID passed exists and was started by the UID asserted
    async with db.session() as _data:
        await _data.task(id=int(data.task_id), asf_uid=data.asf_uid).demand(exceptions.NotFound("Task not found"))
    await interaction.trusted_workflow_run(ctx.payload, int(data.task_id), data.project)
    util.validate_distribution_owner_namespace(data.platform, data.distribution_owner_namespace)
    # TODO: Split the below code into a new function and reuse in /publisher and /distribution / record.
    dd = models.distribution.Data(
        platform=data.platform,
        owner_namespace=data.distribution_owner_namespace,
        package=data.distribution_package,
        version=data.distribution_version,
        details=data.details,
    )
    async with storage.write_as_project_release_manager(release.safe_project_key, data.asf_uid) as warm:
        _dist, _added, metadata = await warm.distributions.record_from_data(
            release.safe_key, data.staging, dd, allow_retries=True
        )
        if metadata is None:
            log.warning("Distribution could not be found, ATR will retry this automatically")

    return models.api.DistributionRecordFromWorkflowResults(
        endpoint="/distribute/record_from_workflow",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER_PROJECT,
    response=(models.api.DistributionStageResults, 200),
    rate_limit=(60, datetime.timedelta(hours=1)),
)
async def distribution_stage(
    _distribution_stage: Literal["distribution/stage"],
    data: models.api.DistributionStageArgs,
) -> DictResponse:
    """
    URL: POST /distribution/stage

    Record a staging distribution for a draft release.

    This takes the token a GitHub workflow gets from publisher/jwt/create, as well as a personal one.
    """
    asf_uid = _jwt_asf_uid()
    util.validate_distribution_owner_namespace(data.platform, data.distribution_owner_namespace)
    from_workflow = jwtoken.project_scope(getattr(quart.g, "jwt_claims", {})) is not None
    release = await interaction.uploadable_draft(data.project, data.version, asf_uid, from_workflow=from_workflow)
    if release is None:
        raise _no_draft_release(data.project, data.version)
    dd = models.distribution.Data(
        platform=data.platform,
        owner_namespace=data.distribution_owner_namespace,
        package=data.distribution_package,
        version=data.distribution_version,
        details=data.details,
        checksum=data.distribution_checksum,
    )
    try:
        async with storage.write_as_project_release_manager(data.project, asf_uid) as warm:
            # Always a staging record, whatever the caller would like it to be
            await warm.distributions.record_from_data(release.safe_key, True, dd)
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e

    return models.api.DistributionStageResults(
        endpoint="/distribution/stage",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER_PROJECT,
    response=(models.api.DistributionStageRepositoryResults, 200),
    rate_limit=(60, datetime.timedelta(hours=1)),
)
async def distribution_stage_repository(
    _distribution_stage_repository: Literal["distribution/stage/repository"],
    data: models.api.DistributionStageRepositoryArgs,
) -> DictResponse:
    """
    URL: POST /distribution/stage/repository

    Record what staging repositories hold as the staged distributions of a draft release.

    Each repository must be closed. Packages recorded from an earlier staging repository are replaced.
    This takes the token a GitHub workflow gets from publisher/jwt/create, as well as a personal one.
    """
    asf_uid = _jwt_asf_uid()
    from_workflow = jwtoken.project_scope(getattr(quart.g, "jwt_claims", {})) is not None
    release = await interaction.uploadable_draft(data.project, data.version, asf_uid, from_workflow=from_workflow)
    if release is None:
        raise _no_draft_release(data.project, data.version)
    try:
        async with storage.write_as_project_release_manager(data.project, asf_uid) as warm:
            packages = await warm.distributions.stage_from_repositories(release.safe_key, data.repositories)
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e

    return models.api.DistributionStageRepositoryResults(
        endpoint="/distribution/stage/repository",
        packages=packages,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.IgnoreAddResults, 200),
)
async def ignore_add(
    _ignore_add: Literal["ignore/add"],
    data: models.api.IgnoreAddArgs,
) -> DictResponse:
    """
    URL: POST /ignore/add

    Add a check ignore.
    """
    asf_uid = _jwt_asf_uid()
    if not any(data.model_dump().values()):
        raise exceptions.BadRequest("At least one field must be provided")
    async with storage.write(asf_uid) as write:
        wacm = await write.as_project_committee_member(data.project_key)
        await wacm.checks.ignore_add(
            data.project_key,
            data.release_glob,
            data.revision_number,
            data.checker_glob,
            data.primary_rel_path_glob,
            data.member_rel_path_glob,
            data.status,
            data.message_glob,
        )
    return models.api.IgnoreAddResults(
        endpoint="/ignore/add",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.IgnoreDeleteResults, 200),
)
async def ignore_delete(
    _ignore_delete: Literal["ignore/delete"],
    data: models.api.IgnoreDeleteArgs,
) -> DictResponse:
    """
    URL: POST /ignore/delete

    Delete a check ignore.
    """
    asf_uid = _jwt_asf_uid()
    if not any(data.model_dump().values()):
        raise exceptions.BadRequest("At least one field must be provided")
    async with storage.write(asf_uid) as write:
        wacm = await write.as_project_committee_member(data.project_key)
        # TODO: This is more like discard
        # Should potentially check for rowcount, and raise an error if it's 0
        await wacm.checks.ignore_delete(data.id)
    return models.api.IgnoreDeleteResults(
        endpoint="/ignore/delete",
        success=True,
    ).model_dump(mode="json"), 200


# TODO: Rename to ignores
@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.IgnoreListResults, 200),
)
async def ignore_list(
    _ignore_list: Literal["ignore/list"],
    project_key: safe.ProjectKey,
) -> DictResponse:
    """
    URL: GET /ignore/list/<project_key>

    List ignores by project name.
    """
    async with db.session() as data:
        await data.project(key=str(project_key)).demand(exceptions.NotFound())
        ignores = await data.check_result_ignore(project_key=str(project_key)).all()
    return models.api.IgnoreListResults(
        endpoint="/ignore/list",
        ignores=ignores,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PAT,
    response=(models.api.JwtCreateResults, 200),
    rate_limit=(100, datetime.timedelta(hours=1)),
    system_rate_limit=(600, datetime.timedelta(hours=1)),
)
async def jwt_create(
    _jwt_create: Literal["jwt/create"],
    data: models.api.JwtCreateArgs,
) -> DictResponse:
    """
    URL: POST /jwt/create

    Create a JWT.

    The payload must include a valid PAT.
    """
    # Expects {"asfuid": "uid", "pat": "pat-token"}
    # Returns {"asfuid": "uid", "jwt": "jwt-token", "expires": 1713547200}
    asf_uid = data.asfuid
    log.set_asf_uid(asf_uid)
    client_ip = quart.request.remote_addr
    # System tokens take a service-identity context, not the LDAP-backed write().
    if await storage.pat_is_system(data.pat):
        async with storage.write_as_system(storage.WriteAsJwtMintService) as wajms:
            token = await wajms.tokens_issue_system_jwt(data.pat, client_ip)
    else:
        async with storage.write(asf_uid) as write:
            wafc = write.as_foundation_committer()
            token = await wafc.tokens.issue_jwt(data.pat, client_ip)

    return models.api.JwtCreateResults(
        endpoint="/jwt/create",
        asfuid=data.asfuid,
        jwt=token.jwt,
        expires=token.expires,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.KeyAddResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def key_add(
    _key_add: Literal["key/add"],
    data: models.api.KeyAddArgs,
) -> DictResponse:
    """
    URL: POST /key/add

    Add a public OpenPGP key.

    Once associated with the specified committees, the key will appear in the
    automatically generated KEYS file for each committee.
    """
    if (len(data.key) > shared.keys.MAX_PUBLIC_KEY_SIZE) or (len(data.key.encode()) > shared.keys.MAX_PUBLIC_KEY_SIZE):
        raise exceptions.RequestEntityTooLarge(f"Key too large (limit {shared.keys.MAX_PUBLIC_KEY_SIZE} bytes)")
    if util.contains_private_key_text(data.key):
        vars(data)["key"] = ""
        gc.collect()
        raise exceptions.BadRequest(util.PRIVATE_KEY_UPLOAD_WARNING)
    asf_uid = _jwt_asf_uid()
    selected_committee_keys = data.committees
    log.keys_submitted("api:key/add", data.key, asfuid=asf_uid, committee_keys=list(selected_committee_keys))

    async with storage.write(asf_uid) as write:
        wafc = write.as_foundation_committer()
        ocr, publications = await wafc.keys.ensure_stored_one(data.key, datatypes.KeySource.API)
        try:
            key = ocr.result_or_raise()
        except (datatypes.UnknownApacheUidError, ValueError) as e:
            raise exceptions.BadRequest(str(e)) from e

        for selected_committee_key in selected_committee_keys:
            wacm = write.as_committee_member(selected_committee_key)
            oc: outcome.Outcome[datatypes.LinkedCommittee] = await wacm.keys.associate_fingerprint(
                key.key_model.fingerprint
            )
            linked = oc.result_or_raise()
            publications[linked.name] = linked.publication

    notice = shared.keys.publication_added_notice(publications)
    failure = shared.keys.publication_failed_warning(publications)
    return models.api.KeyAddResults(
        endpoint="/key/add",
        fingerprint=key.key_model.fingerprint.upper(),
        warnings=[w for w in (notice, failure) if w is not None],
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.KeyDeleteResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def key_delete(
    _key_delete: Literal["key/delete"],
    data: models.api.KeyDeleteArgs,
) -> DictResponse:
    """
    URL: POST /key/delete

    Delete a public OpenPGP key.

    Warning: we plan to change how key deletion works.
    """
    asf_uid = _jwt_asf_uid()
    fingerprint = data.fingerprint.lower()

    async with storage.write(asf_uid) as write:
        wafc = write.as_foundation_committer()
        # audit_guidance fingerprint ownership verified in storage layer via authenticated user's asfuid
        oc: outcome.Outcome[datatypes.KeyDeletion] = await wafc.keys.delete_key(fingerprint, datatypes.KeySource.API)
        deletion = oc.result_or_raise()

    warning = shared.keys.publication_removed_warning(deletion.publications)
    failure = shared.keys.publication_failed_warning(deletion.publications)
    return models.api.KeyDeleteResults(
        endpoint="/key/delete",
        success=True,
        warnings=[w for w in (warning, failure) if w is not None],
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.KeyGetResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def key_get(
    _key_get: Literal["key/get"],
    fingerprint: unsafe.UnsafeStr,
) -> DictResponse:
    """
    URL: GET /key/get/<fingerprint>

    Get a public OpenPGP key by fingerprint.

    All public OpenPGP keys stored within the database are accessible.
    """
    async with db.session() as data:
        key = await data.signing_certificate(fingerprint=str(fingerprint).lower()).demand(
            exceptions.NotFound(f"Key '{fingerprint!s}' not found")
        )
    return models.api.KeyGetResults(
        endpoint="/key/get",
        key=_key_for_response(key),
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.KeysUploadResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def keys_upload(
    _keys_upload: Literal["keys/upload"],
    data: models.api.KeysUploadArgs,
) -> DictResponse:
    """
    URL: POST /keys/upload

    Upload a public OpenPGP KEYS file.
    """
    filetext = data.filetext
    if (len(filetext) > shared.keys.MAX_KEYS_SIZE) or (len(filetext.encode()) > shared.keys.MAX_KEYS_SIZE):
        raise exceptions.RequestEntityTooLarge(f"KEYS file too large (limit {shared.keys.MAX_KEYS_SIZE} bytes)")
    if util.contains_private_key_text(filetext):
        vars(data)["filetext"] = ""
        del filetext
        gc.collect()
        raise exceptions.BadRequest(util.PRIVATE_KEY_UPLOAD_WARNING)
    asf_uid = _jwt_asf_uid()
    selected_committee_key = safe.CommitteeKey(data.committee)
    log.keys_submitted("api:keys/upload", filetext, asfuid=asf_uid, committee_keys=[str(selected_committee_key)])
    async with storage.write(asf_uid) as write:
        wacm = write.as_committee_member(str(selected_committee_key))
        outcomes, publications = await wacm.keys.ensure_associated(filetext, datatypes.KeySource.API)

        # TODO: It would be nice to serialise the actual outcomes
        # Or, perhaps better yet, to have a standard datatype mapping
        # This would be specified in models.api, then imported into storage.datatypes
        # Or perhaps it should go in models.storage or models.outcomes
        api_outcomes = []
        for oc in outcomes.outcomes():
            api_outcome: models.api.KeysUploadOutcome | None = None
            match oc:
                case outcome.Result(result):
                    api_outcome = models.api.KeysUploadResult(
                        status="success",
                        key=result.key_model,
                    )
                case outcome.Error(error):
                    # TODO: This branch means we must improve the return type
                    match error:
                        case datatypes.PublicKeyError() as pke:
                            api_outcome = models.api.KeysUploadException(
                                status="error",
                                key=pke.key.key_model,
                                error=str(pke),
                                error_type=type(pke).__name__,
                            )
                        case _ as e:
                            api_outcome = models.api.KeysUploadException(
                                status="error",
                                key=None,
                                error=str(e),
                                error_type=type(e).__name__,
                            )
            # Type checker is sure that it can no longer be None
            api_outcomes.append(api_outcome)
    notice = shared.keys.publication_added_notice(publications)
    failure = shared.keys.publication_failed_warning(publications)
    return models.api.KeysUploadResults(
        endpoint="/keys/upload",
        results=api_outcomes,
        success_count=outcomes.result_count,
        error_count=outcomes.error_count,
        submitted_committee=selected_committee_key,
        warnings=[w for w in (notice, failure) if w is not None],
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.KeysUserResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def keys_user(
    _keys_user: Literal["keys/user"],
    asf_uid: unsafe.UnsafeStr,
) -> DictResponse:
    """
    URL: GET /keys/user/<asf_uid>

    List public OpenPGP keys by the ASF UID of a user.
    """
    async with db.session() as data:
        keys = await data.signing_certificate(apache_uid=str(asf_uid), _committees=True).all()
    return models.api.KeysUserResults(
        endpoint="/keys/user",
        keys=await asyncio.to_thread(_user_keys_for_response, keys),
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.PolicyGetResults, 200),
)
async def policy_get(
    _policy_get: Literal["policy/get"],
    project_key: safe.ProjectKey,
) -> DictResponse:
    """
    URL: GET /policy/get/<project_key>

    Get project policy by name.

    Returns the release policy settings for a project.
    If no policy has been configured, defaults are returned.
    """
    async with db.session() as data:
        project = await data.project(key=str(project_key), _release_policy=True, _committee=True).demand(
            exceptions.NotFound()
        )
        security_options = await data.project_security_options(project_key=str(project_key)).get()
    vote_to, vote_cc, vote_bcc = project.policy_recipients(models.sql.RecipientAction.VOTE)
    announce_to, announce_cc, announce_bcc = project.policy_recipients(models.sql.RecipientAction.ANNOUNCE)
    _, result_cc, result_bcc = project.policy_recipients(models.sql.RecipientAction.VOTE_RESULT)
    return models.api.PolicyGetResults(
        endpoint="/policy/get",
        project_key=project.safe_key,
        policy_announce_release_subject=project.policy_announce_release_subject,
        policy_announce_release_template=project.policy_announce_release_template,
        policy_announce_release_template_url=project.policy_announce_release_template_url,
        policy_binary_artifact_paths=project.policy_binary_artifact_paths,
        # The client's model has these two fields. The paths are the project's upload restriction,
        # and nothing holds a branch
        policy_github_compose_workflow_path=security_options.github_upload_workflow_paths if security_options else [],
        policy_github_finish_workflow_path=project.policy_github_finish_workflow_path,
        policy_github_repository_branch="",
        policy_github_repository_name=project.policy_github_repository_name,
        policy_github_vote_workflow_path=project.policy_github_vote_workflow_path,
        policy_license_check_mode=project.policy_license_check_mode,
        policy_vote_recipients=models.api.RecipientDefaults(to=vote_to or None, cc=vote_cc, bcc=vote_bcc),
        policy_announce_recipients=models.api.RecipientDefaults(
            to=announce_to or None, cc=announce_cc, bcc=announce_bcc
        ),
        policy_vote_result_recipients=models.api.ResultRecipientDefaults(cc=result_cc, bcc=result_bcc),
        policy_min_hours=project.policy_min_hours,
        policy_vote_mode=project.policy_vote_mode,
        policy_release_checklist=project.policy_release_checklist,
        policy_source_artifact_paths=project.policy_source_artifact_paths,
        policy_start_vote_subject=project.policy_start_vote_subject,
        policy_start_vote_template=project.policy_start_vote_template,
        policy_start_vote_template_url=project.policy_start_vote_template_url,
        policy_finish_vote_subject=project.policy_finish_vote_subject,
        policy_finish_vote_template=project.policy_finish_vote_template,
        policy_finish_vote_template_url=project.policy_finish_vote_template_url,
        policy_vote_comment_template=project.policy_vote_comment_template,
        policy_vote_comment_template_url=project.policy_vote_comment_template_url,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.PolicyUpdateResults, 200),
)
async def policy_update(
    _policy_update: Literal["policy/update"],
    data: models.api.PolicyUpdateArgs,
) -> DictResponse:
    """
    URL: POST /policy/update

    Update release policy fields for a project.

    Only fields present in the request body are modified.
    """
    asf_uid = _jwt_asf_uid()
    try:
        async with storage.write_as_project_release_manager(data.project, asf_uid) as warm:
            await warm.policy.edit_policy(data.project, data)
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    return models.api.PolicyUpdateResults(
        endpoint="/policy/update",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.SYSTEM_BEARER,
    response=(models.api.ProjectConfigResults, 200),
)
async def project_config_upsert(
    _project_config: Literal["project/config"],
    data: models.api.ProjectConfigArgs,
) -> DictResponse:
    """
    URL: POST /project/config

    Upsert a project's full configuration.

    Creates a project under the specified key if it does not yet exist.
    Otherwise, updates all specified fields for an existing project. With
    sync_mode "full", every field this endpoint can set but the caller omitted
    is reset to its default as well. The GitHub workflow repository, branch and
    workflow path fields are not accepted here in either mode.

    Requires a system token. This endpoint backs the .asf.yaml processor, which
    establishes upstream that the caller may act for the named committee. For an
    existing project, committee_key must match the current value.
    """
    try:
        update_type = sql.UpdateType.ASFYAML_FULL if (data.sync_mode == "full") else sql.UpdateType.ASFYAML
        async with storage.write_as_system(storage.WriteAsAsfYamlService) as waays:
            created = await waays.project_upsert_config(data, update_type=update_type)
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    return models.api.ProjectConfigResults(
        endpoint="/project/config",
        success=True,
        created=created,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ProjectGetResults, 200),
)
async def project_get(
    _project_get: Literal["project/get"],
    project_key: safe.ProjectKey,
) -> DictResponse:
    """
    URL: GET /project/get/<project_key>

    Get a project by name.
    """
    async with db.session() as data:
        project = await data.project(key=str(project_key)).demand(exceptions.NotFound())
    return models.api.ProjectGetResults(
        endpoint="/project/get",
        project=project,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ProjectReleasesResults, 200),
)
async def project_releases(
    _project_releases: Literal["project/releases"],
    project_key: safe.ProjectKey,
    query_args: models.api.ProjectReleasesQuery,
) -> DictResponse:
    """
    URL: GET /project/releases/<project_key>

    List releases by project name.
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    async with db.session() as data:
        await data.project(key=str(project_key)).demand(exceptions.NotFound())
        releases = await data.release(project_key=str(project_key)).all()
    releases = [r for r in releases if (not r.is_embargoed)]
    releases.sort(key=lambda r: (r.released or r.created, r.key), reverse=True)
    return models.api.ProjectReleasesResults(
        endpoint="/project/releases",
        releases=releases[query_args.offset : (query_args.offset + query_args.limit)],
        count=len(releases),
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ProjectsListResults, 200),
)
async def projects_list(
    _projects_list: Literal["projects/list"],
) -> DictResponse:
    """
    URL: GET /projects/list

    List projects.
    """
    # TODO: Add pagination?
    async with db.session() as data:
        projects = await data.project().all()
    return models.api.ProjectsListResults(
        endpoint="/projects/list",
        projects=projects,
    ).model_dump(mode="json"), 200


@api.typed(auth_scheme=api_auth.Auth.BODY_OIDC, response=(models.api.PublisherDistributionRecordResults, 200))
async def publisher_distribution_record(
    _publisher_distribution_record: Literal["publisher/distribution/record"],
    data: models.api.PublisherDistributionRecordArgs,
) -> DictResponse:
    """
    URL: POST /publisher/distribution/record

    Record a distribution with a corroborating GitHub OIDC token.
    """
    ctx = api.auth.trusted_publisher_context()
    try:
        asf_uid, project = await interaction.trusted_project_for_payload(
            ctx.payload,
            ctx.asf_uid,
            interaction.TrustedProjectPhase.FINISH,
        )
    except interaction.ReleasePolicyNotFoundError:
        # TODO: We could perform a more advanced query with multiple in_ statements
        asf_uid, project = await interaction.trusted_project_for_payload(
            ctx.payload,
            ctx.asf_uid,
            interaction.TrustedProjectPhase.COMPOSE,
        )
    util.validate_distribution_owner_namespace(data.platform, data.distribution_owner_namespace)
    async with db.session() as db_data:
        release = await db_data.release(
            project_key=project.key,
            version=str(data.version),
        ).demand(exceptions.NotFound(f"Release {project.key} {data.version!s} not found"))
    dd = models.distribution.Data(
        platform=data.platform,
        owner_namespace=data.distribution_owner_namespace,
        package=data.distribution_package,
        version=data.distribution_version,
        details=data.details,
    )
    async with storage.write_as_project_release_manager(project.safe_key, asf_uid) as warm:
        await warm.distributions.record_from_data(
            release.safe_key,
            data.staging,
            dd,
        )

    return models.api.PublisherDistributionRecordResults(
        endpoint="/publisher/distribution/record",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BODY_OIDC,
    response=(models.api.PublisherJwtCreateResults, 200),
    rate_limit=_TRUSTED_PUBLISHER_FLOOD_LIMIT,
)
async def publisher_jwt_create(
    _publisher_jwt_create: Literal["publisher/jwt/create"],
    data: models.api.PublisherJwtCreateArgs,
) -> DictResponse:
    """
    URL: POST /publisher/jwt/create

    Exchange a GitHub OIDC token for a short lived ATR JWT.

    The ATR JWT can create a release and store files in it, for the one project given in the
    request. It lasts five minutes and can't be refreshed, and each GitHub OIDC token can be
    exchanged only once.
    """
    ctx = api.auth.trusted_publisher_context()
    asf_uid, project = await interaction.compose_project_for_payload(ctx.payload, ctx.asf_uid, data.project)
    payload = ctx.payload
    await _trusted_publisher_rate_limit("publisher/jwt/create", project.safe_key, asf_uid)
    # PMC members and release managers can create a release, so they can make this exchange too
    async with storage.write_as_project_release_manager(project.safe_key, asf_uid) as warm:
        token = await warm.tokens.issue_workflow_jwt(
            payload.actor,
            payload.actor_id,
            project.safe_key,
            payload,
            source_commit=data.source_commit,
            declare_sources=data.declare_sources,
        )

    return models.api.PublisherJwtCreateResults(
        endpoint="/publisher/jwt/create",
        asfuid=asf_uid,
        project=project.safe_key,
        jwt=token.jwt,
        expires=token.expires,
    ).model_dump(mode="json"), 200


@api.typed(auth_scheme=api_auth.Auth.BODY_OIDC, response=(models.api.PublisherReleaseAnnounceResults, 200))
async def publisher_release_announce(
    _publisher_release_announce: Literal["publisher/release/announce"],
    data: models.api.PublisherReleaseAnnounceArgs,
) -> DictResponse:
    """
    URL: POST /publisher/release/announce

    Announce a release with a corroborating GitHub OIDC token.
    """
    ctx = api.auth.trusted_publisher_context()
    asf_uid, project = await interaction.trusted_project_for_payload(
        ctx.payload,
        ctx.asf_uid,
        interaction.TrustedProjectPhase.FINISH,
    )
    try:
        # TODO: Add defaults
        async with storage.write_as_project_release_manager(project.safe_key, asf_uid) as warm:
            await warm.announce.release(
                project_key=project.safe_key,
                version_key=data.version,
                preview_revision_number=data.revision,
                email_to=data.email_to,
                body=data.body,
                fullname=asf_uid,
            )
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e

    return models.api.PublisherReleaseAnnounceResults(
        endpoint="/publisher/release/announce",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BODY_OIDC,
    response=(models.api.PublisherReleaseSourceResults, 201),
    rate_limit=_TRUSTED_PUBLISHER_FLOOD_LIMIT,
)
async def publisher_release_source(
    _publisher_release_source: Literal["publisher/release/source"],
    data: models.api.PublisherReleaseSourceArgs,
) -> DictResponse:
    """
    URL: POST /publisher/release/source

    Declare the repository and commit that source archives in a draft were built from,
    with a corroborating GitHub OIDC token.
    """
    ctx = api.auth.trusted_publisher_context()
    asf_uid, project = await interaction.compose_project_for_payload(ctx.payload, ctx.asf_uid, data.project)
    await _trusted_publisher_rate_limit("publisher/release/source", project.safe_key, asf_uid)
    try:
        async with storage.write_as_project_release_manager(project.safe_key, asf_uid) as warm:
            # Checked before the token is marked as used, so a retry with the same token gets the same 404
            if await interaction.uploadable_draft(project.safe_key, data.version, asf_uid, from_workflow=True) is None:
                raise _no_draft_release(project.safe_key, data.version)
            # A GitHub token can be used for one declaration, as it can for one exchange
            await warm.tokens.consume_workflow_jti(ctx.payload, int(time.time()) + jwtoken.PROJECT_JWT_TTL)
            revision = await warm.release.set_archive_sources(
                project.safe_key, data.version, data.sources, data.expected_revision
            )
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e
    return models.api.PublisherReleaseSourceResults(
        endpoint="/publisher/release/source",
        revision=revision,
    ).model_dump(mode="json"), 201


@api.typed(
    auth_scheme=api_auth.Auth.BODY_OIDC,
    response=(models.api.PublisherSshRegisterResults, 200),
    rate_limit=_TRUSTED_PUBLISHER_FLOOD_LIMIT,
)
async def publisher_ssh_register(
    _publisher_ssh_register: Literal["publisher/ssh/register"],
    data: models.api.PublisherSshRegisterArgs,
) -> DictResponse:
    """
    URL: POST /publisher/ssh/register

    Register an SSH key sent with a corroborating GitHub OIDC token.
    """
    if util.contains_private_key_text(data.ssh_key):
        vars(data)["ssh_key"] = ""
        gc.collect()
        raise exceptions.BadRequest(util.PRIVATE_KEY_UPLOAD_WARNING)
    ctx = api.auth.trusted_publisher_context()
    asf_uid, project = await interaction.compose_project_for_payload(ctx.payload, ctx.asf_uid, data.project)
    payload = ctx.payload
    await _trusted_publisher_rate_limit("publisher/ssh/register", project.safe_key, asf_uid)
    async with storage.write_as_project_release_manager(project.safe_key, asf_uid) as warm:
        fingerprint, expires = await warm.ssh.add_workflow_key(
            payload.actor,
            payload.actor_id,
            project.safe_key,
            data.ssh_key,
            payload,
            source_commit=data.source_commit,
            declare_sources=data.declare_sources,
        )

    return models.api.PublisherSshRegisterResults(
        endpoint="/publisher/ssh/register",
        fingerprint=fingerprint,
        project=project.safe_key,
        expires=expires,
    ).model_dump(mode="json"), 200


@api.typed(auth_scheme=api_auth.Auth.BODY_OIDC, response=(models.api.PublisherVoteResolveResults, 200))
async def publisher_vote_resolve(
    _publisher_vote_resolve: Literal["publisher/vote/resolve"],
    data: models.api.PublisherVoteResolveArgs,
) -> DictResponse:
    """
    URL: POST /publisher/vote/resolve

    Resolve a vote with a corroborating GitHub OIDC token.
    """
    # TODO: Need to be able to resolve and make the release immutable
    ctx = api.auth.trusted_publisher_context()
    asf_uid, project = await interaction.trusted_project_for_payload(
        ctx.payload,
        ctx.asf_uid,
        interaction.TrustedProjectPhase.VOTE,
    )
    try:
        async with storage.write_as_project_release_manager(project.safe_key, asf_uid) as warm:
            release = await _vote_resolve_release(project.safe_key, data.version, asf_uid)
            # TODO: Get fullname and use instead of asf_uid
            # TODO: Add resolution templating to atr.construct
            _release, _voting_round, _success_message, _error_message = await warm.vote.resolve(
                project.safe_key,
                data.version,
                data.resolution,
                asf_uid,
                f"The vote {data.resolution}.",
                expected_vote_mode=release.effective_vote_mode,
                unattended=True,
            )
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e

    return models.api.PublisherVoteResolveResults(
        endpoint="/publisher/vote/resolve",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.ReleaseAnnounceResults, 201),
    rate_limit=(5, datetime.timedelta(hours=1)),
)
async def release_announce(
    _release_announce: Literal["release/announce"],
    data: models.api.ReleaseAnnounceArgs,
) -> DictResponse:
    """
    URL: POST /release/announce

    Announce a release.

    After a vote on a release has passed, if everything is in order and all
    paths are correct, the release can be announced. This will send an email to
    the specified announcement address, and promote the release to the finished
    release phase. Once announced, a release is final and cannot be changed.

    If the body is omitted, it is rendered from the project announce email
    template. The request is refused if that template uses `{{TAG}}` and the
    revision has no tag.
    """
    asf_uid = _jwt_asf_uid()

    try:
        body, fullname = await _release_announce_body(data, asf_uid)

        async with storage.write_as_project_release_manager(data.project, asf_uid) as warm:
            await warm.announce.release(
                project_key=data.project,
                version_key=data.version,
                preview_revision_number=data.revision,
                email_to=data.email_to,
                body=body,
                fullname=fullname,
                email_cc=data.email_cc,
                email_bcc=data.email_bcc,
            )
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e

    return models.api.ReleaseAnnounceResults(
        endpoint="/release/announce",
        success=True,
    ).model_dump(mode="json"), 201


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.ReleaseCommitResults, 200),
)
async def release_commit(
    _release_commit: Literal["release/commit"],
    data: models.api.ReleaseCommitArgs,
) -> DictResponse:
    """
    URL: POST /release/commit

    Record the commit that the source archives in a draft were built from.
    This is the same commit that the upload form asks for, and applies to the whole release.
    Projects with several GitHub repositories declare each archive with release/source instead.
    """
    commit = str(data.commit) if (data.commit is not None) else None
    try:
        async with storage.write(_jwt_asf_uid()) as write:
            wacp = await write.as_project_committee_participant(data.project)
            release = await wacp.release.set_commit_hash(data.project, data.version, commit)
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e
    return models.api.ReleaseCommitResults(
        endpoint="/release/commit",
        release=release,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER_PROJECT,
    response=(models.api.ReleaseCreateResults, 201),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def release_create(
    _release_create: Literal["release/create"],
    data: models.api.ReleaseCreateArgs,
) -> DictResponse:
    """
    URL: POST /release/create

    Create a release.

    Release are created as a draft, which must be composed.
    """
    asf_uid = _jwt_asf_uid()

    try:
        async with storage.write(asf_uid) as write:
            wacp = await write.as_project_committee_participant(data.project)
            release, _project = await wacp.release.start(data.project, data.version)
    except storage.QuotaExceededError:
        # The blueprint's handler reports these, as it keeps the help ID
        raise
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e

    return models.api.ReleaseCreateResults(
        endpoint="/release/create",
        release=release,
    ).model_dump(mode="json"), 201


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.ReleaseDeleteResults, 200),
)
async def release_delete(
    _release_delete: Literal["release/delete"],
    data: models.api.ReleaseDeleteArgs,
) -> DictResponse:
    """
    URL: POST /release/delete

    Delete a release.
    """
    asf_uid = _jwt_asf_uid()
    if not user.is_admin(asf_uid):
        raise exceptions.Forbidden("You do not have permission to delete a release")

    try:
        async with storage.write(asf_uid) as write:
            wafa = write.as_foundation_admin()
            error = await wafa.release.delete(data.project, data.version)
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e
    # Ensure that deletion errors are reported to the user
    if error is not None:
        raise RuntimeError(error)
    return models.api.ReleaseDeleteResults(
        endpoint="/release/delete",
        deleted=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.ReleaseDraftDeleteResults, 200),
)
async def release_draft_delete(
    _release_draft_delete: Literal["release/draft/delete"],
    data: models.api.ReleaseDraftDeleteArgs,
) -> DictResponse:
    """
    URL: POST /release/draft/delete

    Delete a draft release.
    """
    asf_uid = _jwt_asf_uid()

    try:
        async with storage.write(asf_uid) as write:
            # TODO: Should this perhaps be limited to release managers and PMC members?
            wacp = await write.as_project_committee_participant(data.project)
            error = await wacp.release.delete(
                data.project,
                data.version,
                phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
            )
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e
    if error is not None:
        raise RuntimeError(error)
    return models.api.ReleaseDraftDeleteResults(
        endpoint="/release/draft/delete",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ReleaseGetResults, 200),
)
async def release_get(
    _release_get: Literal["release/get"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> DictResponse:
    """
    URL: GET /release/get/<project_key>/<version_key>

    Get a release by project and version.
    """
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound()
        )
    return models.api.ReleaseGetResults(
        endpoint="/release/get",
        release=release,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ReleaseManifestResults, 200),
)
async def release_manifest(
    _release_manifest: Literal["release/manifest"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    revision: safe.RevisionNumber,
) -> DictResponse:
    async with db.session() as data:
        await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound(errors.RELEASE_NOT_FOUND)
        )
    recorded = await attestable.load(project_key, version_key, revision)
    if recorded is None:
        raise exceptions.NotFound(errors.MANIFEST_NOT_FOUND)
    files = []
    for path, content_hash in sorted(attestable.path_hashes(recorded).items()):
        entry = recorded.hashes.get(content_hash)
        sha3_256 = attestable.path_sha3_256(recorded, path)
        files.append(
            models.api.ReleaseManifestFile(
                path=path,
                size=entry.size if (entry is not None) else None,
                digest=f"sha3-256:{sha3_256}" if (sha3_256 is not None) else None,
                swhid_dir_inner=attestable.path_swhid_dir(recorded, path),
            )
        )
    return models.api.ReleaseManifestResults(
        endpoint="/release/manifest",
        project=project_key,
        version=version_key,
        revision=revision,
        files=files,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ReleasePathsResults, 200),
)
async def release_paths(
    _release_paths: Literal["release/paths"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    query_args: models.api.ReleasePathsQuery,
    revision: safe.RevisionNumber | None = None,
) -> DictResponse:
    """
    URL: GET /release/paths/<project_key>/<version_key>[/<revision>]

    List paths in a release by project and version.
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    async with db.session() as data:
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound()
        )
        if revision is not None:
            await data.revision(release_key=release.key, number=str(revision)).demand(exceptions.NotFound())
    if (release.phase == sql.ReleasePhase.RELEASE) and (revision is None):
        files = [published_file.path for published_file in await shared.published.release_files(release)]
        if not files:
            raise exceptions.NotFound("Files not found")
        return models.api.ReleasePathsResults(
            endpoint="/release/paths",
            rel_paths=files[query_args.offset : (query_args.offset + query_args.limit)],
            count=len(files),
        ).model_dump(mode="json"), 200
    if revision is None:
        dir_path = paths.release_directory(release)
    else:
        dir_path = paths.release_directory_version(release) / str(revision)
    if not (await aiofiles.os.path.isdir(dir_path)):
        raise exceptions.NotFound("Files not found")
    files = sorted(str(path) for path in [p async for p in util.paths_recursive(dir_path)])
    return models.api.ReleasePathsResults(
        endpoint="/release/paths",
        rel_paths=files[query_args.offset : (query_args.offset + query_args.limit)],
        count=len(files),
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ReleaseRevisionsResults, 200),
)
async def release_revisions(
    _release_revisions: Literal["release/revisions"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> DictResponse:
    """
    URL: GET /release/revisions/<project_key>/<version_key>

    List revisions by project and version.
    """
    async with db.session() as data:
        release_key = sql.release_key(str(project_key), str(version_key))
        release = await data.release(project_key=str(project_key), version=str(version_key)).demand(
            exceptions.NotFound(f"Release {release_key} not found")
        )
        revisions = await data.revision(release_key=release.key).all()
    if not isinstance(revisions, list):
        revisions = list(revisions)
    revisions.sort(key=lambda rev: rev.number)
    return models.api.ReleaseRevisionsResults(
        endpoint="/release/revisions",
        revisions=revisions,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.ReleaseSourceResults, 201),
)
async def release_source(
    _release_source: Literal["release/source"],
    data: models.api.ReleaseSourceArgs,
) -> DictResponse:
    """
    URL: POST /release/source

    Declare the repository and commit that source archives in a draft were built from, archive by archive.
    Projects with several GitHub repositories must use this, as ATR can't tell which one an archive came from.
    Projects with one repository can instead give the commit when uploading, or with release/commit.
    """
    revision = await _declare_sources(_jwt_asf_uid(), data.project, data.version, data.sources, data.expected_revision)
    return models.api.ReleaseSourceResults(
        endpoint="/release/source",
        revision=revision,
    ).model_dump(mode="json"), 201


@api.typed(
    auth_scheme=api_auth.Auth.BEARER_PROJECT,
    method="POST",
    response=[(models.api.ReleaseStoreResults, 201), (models.api.ReleaseStoreResults, 202)],
)
async def release_store(
    _release_store: Literal["release/store"],
    query_args: models.api.ReleaseStoreQuery,
) -> DictResponse:
    """
    URL: POST /release/store

    Store a file in a release, streaming the raw request body to disk.
    Metadata is passed in the query string, and the body is the file content.
    """
    asf_uid = _jwt_asf_uid()
    try:
        project = safe.ProjectKey(query_args.project)
        version = safe.VersionKey(query_args.version)
        relpath = safe.RelPath(query_args.relpath)
        expected_revision = (
            safe.RevisionNumber(query_args.expected_revision) if (query_args.expected_revision is not None) else None
        )
        source_commit = safe.CommitHash(query_args.source_commit.strip().lower()) if query_args.source_commit else None
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    github_payload, source_commit, declare_sources = await _release_store_sources(source_commit)
    if await interaction.uploadable_draft(project, version, asf_uid, from_workflow=github_payload is not None) is None:
        raise _no_draft_release(project, version)

    source = ""
    try:
        fd, source = tempfile.mkstemp(dir=paths.get_tmp_dir())
        os.close(fd)
        try:
            async with asyncio.timeout(quart.request.body_timeout):
                async with aiofiles.open(source, "wb") as w:
                    async for chunk in quart.request.body:
                        await w.write(chunk)
        except TimeoutError as e:
            raise exceptions.RequestTimeout() from e
        async with storage.write(asf_uid) as write:
            wacp = await write.as_project_committee_participant(project)
            result = await wacp.release.store_file(
                project,
                version,
                relpath,
                pathlib.Path(source),
                expected_revision,
                source_commit,
                github_payload=github_payload,
                declare_sources=declare_sources,
            )
    except (datatypes.PhaseMismatchError, datatypes.RevisionMismatchError) as e:
        raise exceptions.Conflict(str(e))
    except datatypes.ContentInvalidError as e:
        raise exceptions.BadRequest(str(e))
    finally:
        if source:
            with contextlib.suppress(FileNotFoundError):
                await aiofiles.os.remove(source)
    if isinstance(result, sql.Quarantined):
        return models.api.ReleaseStoreResults(
            endpoint="/release/store",
            quarantined=True,
            revision=None,
        ).model_dump(mode="json"), 202
    return models.api.ReleaseStoreResults(
        endpoint="/release/store",
        quarantined=False,
        revision=result,
    ).model_dump(mode="json"), 201


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.ReleaseUploadResults, 201),
)
async def release_upload(
    _release_upload: Literal["release/upload"],
    data: models.api.ReleaseUploadArgs,
) -> DictResponse:
    """
    URL: POST /release/upload

    Upload a file to a release.
    This endpoint could theoretically be more rate limited but we may wish to allow a project/user to upload
    multiple files in a short period of time.
    """
    asf_uid = _jwt_asf_uid()

    # async with db.session() as db_data:
    #     project = await db_data.project(name=data.project, _committee=True).demand(exceptions.NotFound())
    #     # TODO: user.is_participant(project, asf_uid)
    #     if not (user.is_committee_member(project.committee, asf_uid) or user.is_admin(asf_uid)):
    #         raise exceptions.Forbidden("You do not have permission to upload to this project")

    try:
        async with storage.write(asf_uid) as write:
            wacp = await write.as_project_committee_participant(data.project)
            result = await wacp.release.upload_file(data)
    except (datatypes.PhaseMismatchError, datatypes.RevisionMismatchError) as e:
        raise exceptions.Conflict(str(e))
    except datatypes.ContentInvalidError as e:
        raise exceptions.BadRequest(str(e))
    if isinstance(result, sql.Quarantined):
        return {
            "endpoint": "/release/upload",
            "quarantined": True,
            "message": "Upload received. Archive validation in progress.",
        }, 202
    return models.api.ReleaseUploadResults(
        endpoint="/release/upload",
        revision=result,
    ).model_dump(mode="json"), 201


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.ReleasesListResults, 200),
)
async def releases_list(
    _releases_list: Literal["releases/list"],
    query_args: models.api.ReleasesListQuery,
) -> DictResponse:
    """
    URL: GET /releases/list

    List releases.

    The list of releases is paged and can be filtered by phase.
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    via = sql.validate_instrumented_attribute
    not_embargoed = (~via(sql.Release.expedited)) | (via(sql.Release.phase) == sql.ReleasePhase.RELEASE)
    async with db.session() as data:
        statement = sqlmodel.select(sql.Release).where(not_embargoed)

        if query_args.phase:
            try:
                phase_value = sql.ReleasePhase(query_args.phase)
            except ValueError:
                raise exceptions.BadRequest(f"Invalid phase: {query_args.phase}")
            statement = statement.where(sql.Release.phase == phase_value)

        statement = (
            statement.order_by(via(sql.Release.created).desc()).limit(query_args.limit).offset(query_args.offset)
        )

        paged_releases = (await data.execute(statement)).scalars().all()

        count_stmt = sqlalchemy.select(sqlalchemy.func.count(via(sql.Release.key))).where(not_embargoed)
        if query_args.phase:
            phase_value = sql.ReleasePhase(query_args.phase) if query_args.phase else None
            if phase_value is not None:
                count_stmt = count_stmt.where(via(sql.Release.phase) == phase_value)

        count = (await data.execute(count_stmt)).scalar_one()

    return models.api.ReleasesListResults(
        endpoint="/releases/list",
        data=paged_releases,
        count=count,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.SbomGenerateResults, 202),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def sbom_generate(
    _sbom_generate: Literal["sbom/generate"],
    data: models.api.SbomGenerateArgs,
) -> DictResponse:
    asf_uid = _jwt_asf_uid()
    if not str(data.relpath).endswith((".tar.gz", ".tgz", ".zip", ".jar")):
        raise exceptions.BadRequest("SBOM generation requires .tar.gz, .tgz, .zip or .jar files")
    async with db.session() as db_data:
        release_key = sql.release_key(data.project, data.version)
        release = await db_data.release(project_key=str(data.project), version=str(data.version), _committee=True).get()
    if (release is None) or user.embargo_denies(release, asf_uid, is_member=False):
        raise exceptions.NotFound(f"Release {release_key} not found")
    if release.phase != sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT:
        raise exceptions.Conflict(f"Release {release_key} is not a candidate draft")

    try:
        async with storage.write(asf_uid) as write:
            wacp = await write.as_project_committee_participant(data.project)
            task = await wacp.sbom.generate_cyclonedx_revision(
                data.project,
                data.version,
                release.safe_latest_revision_number,
                data.relpath,
            )
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e

    return models.api.SbomGenerateResults(
        endpoint="/sbom/generate",
        task=task,
    ).model_dump(mode="json"), 202


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.SignatureProvenanceResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def signature_provenance(
    _signature_provenance: Literal["signature/provenance"],
    data: models.api.SignatureProvenanceArgs,
) -> DictResponse:
    """
    URL: POST /signature/provenance

    Get the provenance of a signature.
    """
    # POST because this uses significant computation and I/O
    # We receive a file name and an SHA3-256 hash
    # From these we find which committee(s) published the file with a signature
    # Then we deliver the appropriate signing key from the KEYS file(s)
    # And the URL of the KEYS file(s) for them to check

    if (data.version_key is not None) and (data.project_key is None):
        raise exceptions.BadRequest("version_key requires project_key")

    signing_keys: list[models.api.SignatureProvenanceKey] = []
    signature_asc_data = data.signature_asc_text
    sig, _ = openpgp.composed.DetachedSignature.from_armor(signature_asc_data)
    signature_info = sig.signature
    issuer_fingerprints = {fingerprint.lower() for fingerprint in signature_info.issuer_fingerprint()}
    issuer_key_ids = {key_id.lower() for key_id in signature_info.issuer_key_id()}
    if (not issuer_fingerprints) and (not issuer_key_ids):
        raise exceptions.NotFound("No signer fingerprint or key id found")
    async with db.session() as db_data:
        key, signer_fingerprint = await _resolve_signing_key_from_signature(
            db_data, issuer_fingerprints, issuer_key_ids
        )

    if data.project_key is not None:
        matched_committees = await _match_committees_scoped(key.committees, data, _jwt_asf_uid())
    else:
        matched_committees = await _match_committees(key.committees, data, _jwt_asf_uid())

    for committee in matched_committees:
        signing_keys.append(models.api.SignatureProvenanceKey(committee=committee.key))

    if not signing_keys:
        raise exceptions.NotFound("No signing keys found")

    armored = key.ascii_armored_key
    if isinstance(armored, bytes):
        armored = armored.decode("utf-8", errors="replace")

    return models.api.SignatureProvenanceResults(
        endpoint="/signature/provenance",
        fingerprint=signer_fingerprint,
        key_asc_text=pgp.certificate_rearmored(armored),
        committees_with_artifact=signing_keys,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.SshKeyDeleteResults, 201),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def ssh_key_delete(
    _ssh_key_delete: Literal["ssh-key/delete"],
    data: models.api.SshKeyDeleteArgs,
) -> DictResponse:
    """
    URL: POST /ssh-key/delete

    Delete an SSH key.

    An SSH key can only be deleted by the user who owns it.
    """
    asf_uid = _jwt_asf_uid()
    async with storage.write(asf_uid) as write:
        wafc = write.as_foundation_committer()
        await wafc.ssh.delete_key(data.fingerprint)
    return models.api.SshKeyDeleteResults(
        endpoint="/ssh-key/delete",
        success=True,
    ).model_dump(mode="json"), 201


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.SshKeysListResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def ssh_keys_list(
    _ssh_keys_list: Literal["ssh-keys/list"],
    asf_uid: unsafe.UnsafeStr,
    query_args: models.api.SshKeysListQuery,
) -> DictResponse:
    """
    URL: GET /ssh-keys/list/<asf_uid>

    List SSH keys by ASF UID.
    """
    try:
        validation.pagination_args_validate(query_args)
    except ValueError as e:
        raise exceptions.BadRequest(str(e))
    via = sql.validate_instrumented_attribute
    async with db.session() as data:
        statement = (
            sqlmodel.select(sql.SSHKey)
            .where(sql.SSHKey.asf_uid == str(asf_uid))
            .limit(query_args.limit)
            .offset(query_args.offset)
            .order_by(via(sql.SSHKey.fingerprint).asc())
        )
        paged_keys = (await data.execute(statement)).scalars().all()

        count_stmt = sqlalchemy.select(sqlalchemy.func.count(via(sql.SSHKey.fingerprint)))
        count = (await data.execute(count_stmt)).scalar_one()

    return models.api.SshKeysListResults(
        endpoint="/ssh-keys/list",
        data=paged_keys,
        count=count,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.TaskGetResults, 200),
)
async def task_get(
    _task_get: Literal["task/get"],
    task_id: int,
) -> DictResponse:
    asf_uid = _jwt_asf_uid()
    async with db.session() as data:
        task = await data.task(id=task_id).get()
        release = None
        if (task is not None) and (task.project_key is not None) and (task.version_key is not None):
            release = await data.release(project_key=task.project_key, version=task.version_key, _committee=True).get()
    if (task is None) or (task.asf_uid != asf_uid):
        raise exceptions.NotFound(f"Task {task_id} not found")
    if (release is not None) and user.embargo_hides_release(release, asf_uid, is_member=False):
        raise exceptions.NotFound(f"Task {task_id} not found")
    return models.api.TaskGetResults(
        endpoint="/task/get",
        task=task,
    ).model_dump(mode="json"), 200


@api.typed(auth_scheme=api_auth.Auth.BODY_OIDC, response=(models.api.DistributeStatusUpdateResults, 200))
async def update_distribution_task_status(
    _distribute_task_status: Literal["distribute/task/status"],
    data: models.api.DistributeStatusUpdateArgs,
) -> DictResponse:
    """
    URL: POST /distribute/task/status

    Update the status of a distribution task
    Validates the caller is a Github workflow, triggered by ATR itself
    """
    ctx = api.auth.trusted_publisher_context()
    # If UID is not none, this is a non-ATR workflow, which is unsupported.
    if ctx.asf_uid is not None:
        raise exceptions.Forbidden("This endpoint may only be called by ATR")
    if data.run_id != ctx.payload.run_id:
        raise exceptions.Forbidden("Workflow run ID does not match the JWT")
    async with db.session() as db_data:
        status = await db_data.workflow_status(
            workflow_id=data.workflow,
            project_key=str(data.project_key),
            run_id=int(data.run_id),
        ).demand(exceptions.NotFound(f"Workflow {data.workflow} not found"))
        status.status = data.status
        status.message = data.message
        await db_data.commit()
    return models.api.DistributeStatusUpdateResults(
        endpoint="/distribute/task/status",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.UserInfoResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def user_info(
    _user_info: Literal["user/info"],
) -> DictResponse:
    """
    URL: GET /user/info

    Get information about a user.
    """
    asf_uid = _jwt_asf_uid()
    authorisation = await principal.Authorisation(asf_uid)
    participant_of = authorisation.participant_of()
    member_of = authorisation.member_of()
    return models.api.UserInfoResults(
        endpoint="/user/info",
        participant_of=list(participant_of),
        member_of=list(member_of),
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.PUBLIC,
    response=(models.api.UsersListResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def users_list(
    _users_list: Literal["users/list"],
) -> DictResponse:
    """
    URL: GET /users/list

    List known users.

    This is not a list of all ASF users, but only those known to ATR.
    """
    # It is not even a list of users who have logged in to ATR
    # Only those who has stored certain kinds of data:
    # PersonalAccessToken.asfuid
    # PersonalAccessToken.created_by
    # SSHKey.asf_uid
    # SigningCertificate.apache_uid
    # Revision.asfuid
    async with db.session() as data:
        # TODO: Combine these queries
        via = sql.validate_instrumented_attribute
        result = await data.execute(sqlalchemy.select(via(sql.PersonalAccessToken.asfuid)).distinct())
        pat_uids = set(result.scalars().all())

        result = await data.execute(sqlalchemy.select(via(sql.PersonalAccessToken.created_by)).distinct())
        pat_creator_uids = set(result.scalars().all())

        result = await data.execute(sqlalchemy.select(via(sql.SSHKey.asf_uid)).distinct())
        ssh_uids = set(result.scalars().all())

        result = await data.execute(
            sqlalchemy.select(via(sql.SigningCertificate.apache_uid))
            .where(via(sql.SigningCertificate.deleted).is_(None))
            .distinct()
        )
        public_signing_uids = set(result.scalars().all())

        result = await data.execute(sqlalchemy.select(via(sql.Revision.asfuid)).distinct())
        revision_uids = set(result.scalars().all())

        users = pat_uids | pat_creator_uids | ssh_uids | public_signing_uids | revision_uids
        users -= {None}
        # Don't expose the system service identity as a "user".
        users -= {constants.SYSTEM_SERVICE_UID}
    return models.api.UsersListResults(
        endpoint="/users/list",
        users=sorted(users),
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.VoteCastResults, 200),
    rate_limit=(60, datetime.timedelta(hours=1)),
)
async def vote_cast(
    _vote_cast: Literal["vote/cast"],
    data: models.api.VoteCastArgs,
) -> DictResponse:
    """
    URL: POST /vote/cast

    Cast a Trusted Vote ballot.
    """
    asf_uid = _jwt_asf_uid()
    async with db.session() as db_data:
        release_key = sql.release_key(data.project, data.version)
        release = await db_data.release(project_key=str(data.project), version=str(data.version), _committee=True).get()
    if (release is None) or user.embargo_denies(release, asf_uid, is_member=False):
        raise exceptions.NotFound(f"Release {release_key} not found")

    fullname = await _ldap_fullname(asf_uid)
    try:
        async with storage.write(asf_uid) as write:
            wafc = write.as_foundation_committer()
            email_to, error_message = await wafc.vote.cast_trusted(
                data.project,
                data.version,
                data.choice,
                data.comment,
                fullname,
            )
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e

    if error_message:
        raise exceptions.Conflict(error_message)

    return models.api.VoteCastResults(
        endpoint="/vote/cast",
        success=True,
        receipt_email_to=email_to,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.VoteResolveResults, 200),
    rate_limit=(10, datetime.timedelta(hours=1)),
)
async def vote_resolve(
    _vote_resolve: Literal["vote/resolve"],
    data: models.api.VoteResolveArgs,
) -> DictResponse:
    """
    URL: POST /vote/resolve

    Resolve a vote.

    A vote can be resolved as passed, failed, or cancelled.
    """
    asf_uid = _jwt_asf_uid()
    # try:
    try:
        async with storage.write_as_project_release_manager(data.project, asf_uid) as warm:
            release, resolution_body, fullname = await _vote_resolve_release_and_body(warm, data, asf_uid)
            # TODO: Get fullname and use instead of asf_uid
            # TODO: Add resolution templating to atr.construct
            _release, _voting_round, _success_message, _error_message = await warm.vote.resolve(
                data.project,
                data.version,
                data.resolution,
                fullname,
                resolution_body,
                expected_vote_seq=release.current_vote_seq,
                expected_vote_mode=release.effective_vote_mode,
                early_reason=data.early_reason,
            )
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e
    # except Exception as e:
    #     import atr.log as log
    #     import traceback
    #     log.info(traceback.format_exc())
    #     raise exceptions.BadRequest(str(e))

    return models.api.VoteResolveResults(
        endpoint="/vote/resolve",
        success=True,
    ).model_dump(mode="json"), 200


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.VoteStartResults, 201),
    rate_limit=(5, datetime.timedelta(hours=1)),
)
async def vote_start(
    _vote_start: Literal["vote/start"],
    data: models.api.VoteStartArgs,
) -> DictResponse:
    """
    URL: POST /vote/start

    Start a vote.

    If the subject or body is omitted, it is rendered from the project vote
    email templates. The request is refused if a template uses `{{COMMIT}}`,
    `{{TAG}}` or `{{STAGING_REPOSITORIES}}` and the release has no value for it,
    or if it uses `{{RELEASE_NOTES}}` and the request has no `release_notes`.
    It is also refused if `release_notes` is given and no email would have it.
    """
    asf_uid = _jwt_asf_uid()

    try:
        async with db.session() as db_data:
            release_key = sql.release_key(data.project, data.version)
            release = await db_data.release(
                project_key=str(data.project),
                version=str(data.version),
                _project=True,
                _committee=True,
                _project_release_policy=True,
            ).get()
            if (release is None) or user.embargo_denies(release, asf_uid, is_member=False):
                raise storage.AccessError(f"Release not found: {release_key}", status=404)
            if release.latest_revision_number is None:
                raise exceptions.BadRequest("Release has no revisions yet")
            committee = release.committee
            if committee is None:
                raise storage.AccessError("No committee found for project - Invalid state", status=500)
            list_domain = committee.list_domain
            is_podling = committee.is_podling
            automatic_vote_resolution = committee.effective_automatic_vote_resolution
            dev_lists = await interaction.committee_dev_lists(committee, db_data)
            scanned_revision = release.safe_latest_revision_number
            if (data.revision is not None) and (data.revision != scanned_revision):
                raise exceptions.Conflict("A newer revision appeared, please refresh and try again.")
            if data.revision is None:
                await _vote_start_implicit_revision(db_data, release, scanned_revision, asf_uid)

        permitted_recipients = util.permitted_podling_first_round_recipients(
            asf_uid,
            list_domain,
            is_podling=is_podling,
            settings=await interaction.release_settings(release),
            dev_lists=dev_lists,
        )
        if data.email_to not in permitted_recipients:
            raise exceptions.Forbidden("Invalid mailing list choice")
        util.validate_email_recipients(data)
        vote_duration = data.vote_duration
        if vote_duration is None:
            vote_duration = (await interaction.release_settings(release)).policy_min_hours
        util.validate_vote_duration(vote_duration)

        subject, body, fullname = await _vote_start_subject_and_body(
            data, release, asf_uid, scanned_revision, vote_duration
        )

        async with storage.write_as_project_release_manager(data.project, asf_uid) as warm:
            task = await warm.vote.start(
                data.email_to,
                data.project,
                data.version,
                vote_duration,
                subject,
                body,
                fullname,
                permitted_recipients=permitted_recipients,
                email_cc=data.email_cc,
                email_bcc=data.email_bcc,
                second_round_email_to=data.second_round_email_to,
                expected_vote_mode=release.effective_vote_mode,
                expected_automatic_vote_resolution=automatic_vote_resolution,
                expected_revision=scanned_revision,
                notify_when_finished=data.notify_when_finished,
                automatic_resolve_when_finished=data.automatic_resolve_when_finished,
                automatic_publish_when_resolved=data.automatic_publish_when_resolved,
                download_path_suffix=await construct.effective_download_path_suffix(release),
                acknowledged_concerns=frozenset(data.concerns_noted),
                release_notes=data.release_notes or "",
            )
    # except Exception as e:
    #     import traceback
    #     import atr.log as log
    #     log.info(traceback.format_exc())
    #     raise exceptions.BadRequest(str(e))
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e

    return models.api.VoteStartResults(
        endpoint="/vote/start",
        task=task,
    ).model_dump(mode="json"), 201


@api.typed(
    auth_scheme=api_auth.Auth.BEARER,
    response=(models.api.VoteTabulateResults, 200),
)
async def vote_tabulate(
    _vote_tabulate: Literal["vote/tabulate"],
    data: models.api.VoteTabulateArgs,
) -> DictResponse:
    """
    URL: POST /vote/tabulate

    Tabulate a vote. Public data which is available to all logged-in committers (JWT Auth).
    """
    async with db.session() as db_data:
        release_key = sql.release_key(data.project, data.version)
        release = await db_data.release(
            project_key=str(data.project),
            version=str(data.version),
            _project_release_policy=True,
            _committee=True,
        ).demand(exceptions.NotFound(f"Release {release_key} not found"))

    if user.embargo_denies(release, _jwt_asf_uid(), is_member=False):
        raise exceptions.NotFound(f"Release {release_key} not found")

    is_trusted = (release.effective_vote_mode == sql.VoteMode.TRUSTED) and (release.current_vote_seq is not None)
    trusted_ballots, trusted_summary, trusted_passed = await _vote_tabulate_trusted(release, is_trusted)
    details = await _vote_tabulate_email_details(release, is_trusted)

    return models.api.VoteTabulateResults(
        endpoint="/vote/tabulate",
        details=details,
        vote_mode=release.effective_vote_mode,
        vote_seq=release.current_vote_seq,
        trusted_ballots=trusted_ballots,
        trusted_summary=trusted_summary,
        trusted_passed=trusted_passed,
    ).model_dump(mode="json"), 200


async def _declare_sources(
    asf_uid: str,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    sources: list[models.api.SourceDeclaration],
    expected_revision: safe.RevisionNumber | None,
) -> sql.Revision:
    if await interaction.uploadable_draft(project_key, version_key, asf_uid, from_workflow=False) is None:
        raise _no_draft_release(project_key, version_key)
    try:
        async with storage.write(asf_uid) as write:
            wacp = await write.as_project_committee_participant(project_key)
            return await wacp.release.set_archive_sources(project_key, version_key, sources, expected_revision)
    except storage.AccessError as e:
        raise _http_exception_from_storage_access_error(e) from e


def _http_exception_from_storage_access_error(error: storage.AccessError) -> exceptions.HTTPException:
    message = str(error)
    status = error.status or 500
    if status == 400:
        return exceptions.BadRequest(message)
    if status == 401:
        return exceptions.Unauthorized(message)
    if status == 403:
        return exceptions.Forbidden(message)
    if status == 404:
        return exceptions.NotFound(message)
    if status == 409:
        return exceptions.Conflict(message)
    if status == 502:
        return exceptions.BadGateway(message)
    if status == 503:
        return exceptions.ServiceUnavailable(message)
    return exceptions.InternalServerError(message)


def _issuer_matches_component(
    fingerprint: str,
    key_id: str,
    issuer_fingerprints: set[str],
    issuer_key_ids: set[str],
) -> bool:
    fingerprint_matches = (not issuer_fingerprints) or (fingerprint in issuer_fingerprints)
    key_id_matches = (not issuer_key_ids) or (key_id in issuer_key_ids)
    return fingerprint_matches and key_id_matches


class TestProjectStatusArgs(pydantic.BaseModel):
    project_key: safe.ProjectKey


@api.typed(auth_scheme=api_auth.Auth.PUBLIC, hidden=True)
async def test_activate_project(
    _test_activate_project: Literal["test/activate-project"],
    data: TestProjectStatusArgs,
) -> DictResponse:
    """
    URL: POST /test/activate-project

    Restore a project to ACTIVE status (test mode only).
    """
    if not config.is_test_mode():
        return quart.abort(404)
    async with db.session() as session:
        project = await session.project(key=str(data.project_key)).get()
        if not project:
            return quart.abort(404)
        project = await session.merge(project)
        project.status = sql.ProjectStatus.ACTIVE
        await session.commit()
    return {"ok": True, "project_key": str(data.project_key)}, 200


@api.typed(auth_scheme=api_auth.Auth.PUBLIC, hidden=True)
async def test_archive_project(
    _test_archive_project: Literal["test/archive-project"],
    data: TestProjectStatusArgs,
) -> DictResponse:
    """
    URL: POST /test/archive-project

    Set a project to DORMANT status, as a PMC archive does (test mode only).
    """
    if not config.is_test_mode():
        return quart.abort(404)
    async with db.session() as session:
        project = await session.project(key=str(data.project_key)).get()
        if not project:
            return quart.abort(404)
        project = await session.merge(project)
        project.status = sql.ProjectStatus.DORMANT
        await session.commit()
    return {"ok": True, "project_key": str(data.project_key)}, 200


def _jwt_asf_uid() -> str:
    claims = getattr(quart.g, "jwt_claims", {})
    asf_uid = claims.get("sub")
    if not isinstance(asf_uid, str):
        raise errors.ASFQuartException(f"Invalid token subject: {asf_uid!r}, type: {type(asf_uid)}", errorcode=401)
    return asf_uid


def _key_for_response(key: sql.SigningCertificate) -> sql.SigningCertificate:
    armored = key.ascii_armored_key
    if isinstance(armored, bytes):
        armored = armored.decode("utf-8", errors="replace")
    values = key.model_dump(exclude={"ascii_armored_key"})
    try:
        values["ascii_armored_key"] = pgp.certificate_rearmored(armored)
    except ValueError as e:
        raise ValueError(f"Cannot armor certificate {key.fingerprint}: {e}") from e
    return sql.SigningCertificate.model_validate(values)


async def _ldap_fullname(asf_uid: str) -> str:
    try:
        result = await ldap.account_lookup(asf_uid)
    except Exception as e:
        log.warning(f"LDAP fullname lookup failed for {asf_uid}: {e}")
        return asf_uid
    if (result is not None) and result.cn:
        return result.cn[0]
    return asf_uid


async def _match_artifact_rows(
    db_data: db.Session,
    project_keys: list[str],
    data: models.api.SignatureProvenanceArgs,
    version: safe.VersionKey | None = None,
) -> bool:
    if not project_keys:
        return False
    via = sql.validate_instrumented_attribute
    query = (
        sqlmodel.select(via(sql.Artifact.signature_path))
        .where(via(sql.Artifact.project_key).in_(project_keys))
        .where(sql.Artifact.signature_sha3_256 == data.signature_sha3_256)
        .where(db.catalogued_artifact())
    )
    if version is not None:
        query = query.where(sql.Artifact.version == str(version))
    signature_paths = (await db_data.execute(query)).scalars()
    return any(
        (signature_path is not None) and (signature_path.rsplit("/", 1)[-1] == data.signature_file_name)
        for signature_path in signature_paths
    )


async def _match_committees(
    key_committees: list[sql.Committee], data: models.api.SignatureProvenanceArgs, asf_uid: str
) -> list[sql.Committee]:
    matched: dict[str, sql.Committee] = {}
    async with db.session() as db_data:
        for committee in key_committees:
            if committee.key in matched:
                continue
            projects = await db_data.project(committee_key=committee.key).all()
            if await _match_artifact_rows(db_data, [project.key for project in projects], data):
                matched[committee.key] = committee
                continue
            release_dirs: list[safe.StatePath] = []
            for project in projects:
                releases = await db_data.release(project_key=project.key).all()
                visible = [r for r in releases if (not user.embargo_hides_release(r, asf_uid, is_member=False))]
                release_dirs.extend(paths.release_directory(release) for release in visible)
            for release_dir in release_dirs:
                if await _match_release(release_dir, data):
                    matched[committee.key] = committee
                    break
    return list(matched.values())


async def _match_committees_scoped(
    key_committees: list[sql.Committee], data: models.api.SignatureProvenanceArgs, asf_uid: str
) -> list[sql.Committee]:
    project_key = data.project_key
    if project_key is None:
        return []

    committees_by_key = {c.key: c for c in key_committees}

    async with db.session() as db_data:
        project = await db_data.project(key=str(project_key)).get()
        if (project is None) or (project.committee_key is None):
            return []

        committee = committees_by_key.get(project.committee_key)
        if committee is None:
            return []

        if await _match_artifact_rows(db_data, [str(project_key)], data, version=data.version_key):
            return [committee]

        if data.version_key is not None:
            release = await db_data.release(
                project_key=str(project_key),
                version=str(data.version_key),
            ).get()
            if release is None:
                return []
            if user.embargo_denies(release, asf_uid, is_member=False):
                return []
            release_dirs = [paths.release_directory(release)]
        else:
            releases = await db_data.release(project_key=str(project_key)).all()
            visible = [r for r in releases if (not user.embargo_hides_release(r, asf_uid, is_member=False))]
            release_dirs = [paths.release_directory(release) for release in visible]

        for release_dir in release_dirs:
            if await _match_release(release_dir, data):
                return [committee]

    return []


async def _match_release(release_directory: safe.StatePath, data: models.api.SignatureProvenanceArgs) -> bool:
    async for rel_path in util.paths_recursive(release_directory):
        if rel_path.as_path().name == data.signature_file_name:
            abs_path = release_directory / rel_path
            try:
                async with aiofiles.open(abs_path, "rb") as f:
                    rel_path_data = await f.read()
            except FileNotFoundError:
                continue
            except OSError:
                log.exception(f"Failed to read signature file {abs_path}")
                continue
            rel_path_sha3_256 = hashlib.sha3_256(rel_path_data).hexdigest()
            if rel_path_sha3_256 == data.signature_sha3_256:
                return True
    return False


def _matched_issuer_fingerprint(
    key: openpgp.composed.SignedPublicKey,
    issuer_fingerprints: set[str],
    issuer_key_ids: set[str],
) -> str | None:
    key_fingerprint = key.fingerprint.lower()
    if _issuer_matches_component(key_fingerprint, key.key_id.lower(), issuer_fingerprints, issuer_key_ids):
        return key_fingerprint
    for subkey in key.public_subkeys:
        subkey_fingerprint = subkey.key.fingerprint.lower()
        if _issuer_matches_component(
            subkey_fingerprint, subkey.key.key_id.lower(), issuer_fingerprints, issuer_key_ids
        ):
            return subkey_fingerprint
    return None


def _no_draft_release(project_key: safe.ProjectKey, version_key: safe.VersionKey) -> exceptions.NotFound:
    # One answer whether the release is missing, past its draft, or one this caller is never shown
    return exceptions.NotFound(f"There is no draft release {project_key!s} {version_key!s} to add to")


def _primary_and_subkeys(key: sql.SigningCertificate) -> list[models.api.KeyPrimaryOrSubkey] | None:
    try:
        certificate = pgp.certificate_for_fingerprint(key.ascii_armored_key, key.fingerprint)
        if certificate is None:
            raise ValueError("the stored block holds another key")
        facts = pgp.signing_key_facts(certificate)
    except ValueError as e:
        log.warning(f"Could not read the primary and subkeys of {key.fingerprint}: {e}")
        return None
    return [models.api.KeyPrimaryOrSubkey.model_validate(fact, from_attributes=True) for fact in facts]


async def _release_announce_body(data: models.api.ReleaseAnnounceArgs, asf_uid: str) -> tuple[str, str]:
    fullname = await _ldap_fullname(asf_uid)
    if data.body is not None:
        return data.body, fullname
    async with db.session() as db_data:
        release_key = sql.release_key(data.project, data.version)
        release = await db_data.release(
            project_key=str(data.project),
            version=str(data.version),
            phase=sql.ReleasePhase.RELEASE_PREVIEW,
            _project=True,
            _project_release_policy=True,
        ).get()
    if (release is None) or user.embargo_denies(release, asf_uid, is_member=False):
        raise storage.AccessError(f"Release not found: {release_key}", status=404)
    revision_number = data.revision
    if revision_number is None:
        revision_number = release.safe_latest_revision_number
    options = construct.AnnounceReleaseOptions(
        asfuid=asf_uid,
        fullname=fullname,
        project_key=data.project,
        version_key=data.version,
        revision_number=revision_number,
    )
    template = await construct.resolve_template(release, "announce_release")
    _, body = await construct.announce_release_subject_and_body("", template.body, options)
    return body, fullname


async def _release_store_sources(
    source_commit: safe.CommitHash | None,
) -> tuple[models.github.TrustedPublisherPayload | None, safe.CommitHash | None, bool]:
    claims = getattr(quart.g, "jwt_claims", {})
    if jwtoken.project_scope(claims) is None:
        return None, source_commit, True
    # For a project JWT the sources were set at the exchange
    if source_commit is not None:
        raise exceptions.BadRequest("The source commit is set when this token is issued, and can't be given here")
    async with db.session() as data:
        row = await data.workflow_jwt(jti=claims["jti"]).demand(exceptions.Unauthorized("Token has been revoked"))
    github_payload = models.github.TrustedPublisherPayload.model_validate(row.github_payload)
    declared = safe.CommitHash(row.source_commit) if (row.source_commit is not None) else None
    return github_payload, declared, row.declare_sources


async def _resolve_signing_key_from_signature(
    db_data: db.Session,
    issuer_fingerprints: set[str],
    issuer_key_ids: set[str],
) -> tuple[sql.SigningCertificate, str]:
    signing_key = await _signing_key_for_issuer(db_data, issuer_fingerprints, issuer_key_ids)
    if signing_key is not None:
        stored = await db_data.signing_certificate(
            fingerprint=signing_key.certificate_fingerprint, _committees=True
        ).get()
        if stored is not None:
            return stored, signing_key.fingerprint
    candidates = await db_data.signing_certificate(_committees=True).all()
    for stored in candidates:
        matched_fingerprint = _stored_certificate_issuer_match(stored, issuer_fingerprints, issuer_key_ids)
        if matched_fingerprint is not None:
            return stored, matched_fingerprint
    raise exceptions.NotFound("No matching signing key found for signature")


async def _signing_key_for_issuer(
    db_data: db.Session,
    issuer_fingerprints: set[str],
    issuer_key_ids: set[str],
) -> sql.SigningKey | None:
    via = sql.validate_instrumented_attribute
    statement = (
        sqlmodel.select(sql.SigningKey)
        .join(sql.SigningCertificate)
        .where(via(sql.SigningCertificate.deleted).is_(None))
    )
    if issuer_fingerprints:
        statement = statement.where(via(sql.SigningKey.fingerprint).in_(sorted(issuer_fingerprints)))
    if issuer_key_ids:
        statement = statement.where(via(sql.SigningKey.key_id).in_(sorted(issuer_key_ids)))
    signing_keys = (await db_data.execute(statement)).scalars().all()
    if len(signing_keys) > 1:
        raise exceptions.Conflict("Signature issuer matches more than one signing key")
    return signing_keys[0] if signing_keys else None


def _stored_certificate_issuer_match(
    stored: sql.SigningCertificate,
    issuer_fingerprints: set[str],
    issuer_key_ids: set[str],
) -> str | None:
    armored = stored.ascii_armored_key
    if isinstance(armored, bytes):
        armored = armored.decode("utf-8", errors="replace")
    try:
        parsed = pgp.certificate_for_fingerprint(armored, stored.fingerprint)
    except Exception as e:
        log.info(f"Failed to parse key {stored.fingerprint}: {e}")
        return None
    if parsed is None:
        return None
    return _matched_issuer_fingerprint(parsed, issuer_fingerprints, issuer_key_ids)


async def _trusted_publisher_rate_limit(scope: str, project_key: safe.ProjectKey, asf_uid: str) -> None:
    # Keyed by project and committer, as GitHub runners share addresses
    await ratelimit.check(
        scope, f"{project_key}:{asf_uid}", _TRUSTED_PUBLISHER_EXCHANGE_HOURLY, datetime.timedelta(hours=1)
    )


def _user_keys_for_response(keys: Sequence[sql.SigningCertificate]) -> list[models.api.KeysUserKey]:
    user_keys = []
    for key in keys:
        response = _key_for_response(key)
        user_key = models.api.KeysUserKey(
            **response.model_dump(),
            committee_keys=sorted(committee.key for committee in key.committees),
            primary_and_subkeys=_primary_and_subkeys(response),
        )
        user_keys.append(user_key)
    return user_keys


async def _vote_resolve_release(
    project_key: safe.ProjectKey, version_key: safe.VersionKey, asf_uid: str
) -> sql.Release:
    async with db.session() as db_data:
        release = await db_data.release(
            project_key=str(project_key),
            version=str(version_key),
            phase=sql.ReleasePhase.RELEASE_CANDIDATE,
            _project_release_policy=True,
        ).get()
    if (release is None) or user.embargo_denies(release, asf_uid, is_member=False):
        raise storage.AccessError("Release not found", status=404)
    if (
        (release.effective_vote_mode != sql.VoteMode.TRUSTED)
        and (str(project_key) not in _EMAIL_VOTE_RESOLVE_PROJECTS)
        and (not (config.is_test_mode() and (str(project_key) == "test-client")))
    ):
        raise storage.AccessError(
            "Resolving votes through the API is only available with streamlined voting (vote mode trusted)", status=403
        )
    return release


async def _vote_resolve_release_and_body(
    warm: storage.WriteAsReleaseManager, data: models.api.VoteResolveArgs, asf_uid: str
) -> tuple[sql.Release, str, str]:
    release = await _vote_resolve_release(data.project, data.version, asf_uid)
    if release.committee is None:
        raise storage.AccessError(errors.RELEASE_NO_COMMITTEE, status=500)
    fullname = await _ldap_fullname(asf_uid)
    template = await construct.resolve_template(release, "finish_vote")
    body = construct.finish_vote_body(
        template.body,
        {
            "ATR_TALLY": await _vote_resolve_tally(warm, release),
            "COMMITTEE": "Incubator" if release.podling_thread_id else release.committee.display_name,
            "CYCLE": cycles.cycle_text(release.project, release.version),
            "MAJOR_VERSION": construct.major_version(release.version),
            "OUTCOME": "was cancelled" if (data.resolution == "cancelled") else data.resolution,
            "PROJECT_NAME": release.project.short_display_name,
            "VERSION": release.version,
            "YOUR_ASF_ID": asf_uid,
            "YOUR_FULL_NAME": fullname,
        },
    )
    return release, body, fullname


async def _vote_resolve_tally(warm: storage.WriteAsReleaseManager, release: sql.Release) -> str:
    vote_round = interaction.trusted_vote_round(release)
    binding_label, non_binding_label = user.binding_terminology(vote_round)
    thread_id = None
    latest_vote_task = await interaction.release_current_vote_task(release)
    if (latest_vote_task is not None) and (not release.expedited):
        archive_url = await warm.cache.get_message_archive_url(
            interaction.task_mid_get(latest_vote_task), interaction.task_recipient_get(latest_vote_task)
        )
        thread_id = archive_url.split("/")[-1] if archive_url else None
    if (release.effective_vote_mode == sql.VoteMode.TRUSTED) and (release.current_vote_seq is not None):
        ballots = await interaction.ballots_for_resolution(release.key, release.current_vote_seq)
        summary = await interaction.trusted_ballot_summary(release, ballots)
        return tabulate.trusted_tally_block(
            summary, binding_label, non_binding_label, thread_id=thread_id, podling_thread_id=release.podling_thread_id
        )
    if thread_id is None:
        return ""
    try:
        committee = await tabulate.vote_committee(thread_id, release)
        details = await tabulate.vote_details(committee, thread_id, release)
    except (util.FetchError, ValueError) as e:
        log.warning(f"Email tabulation unavailable for {release.key}: {e}")
        return ""
    return tabulate.email_tally_block(
        details.votes,
        details.summary,
        thread_id,
        binding_label,
        non_binding_label,
        release.podling_thread_id,
        binding_member_label=user.binding_member_label(vote_round),
    )


async def _vote_start_implicit_revision(
    db_data: db.Session, release: sql.Release, revision_number: safe.RevisionNumber, asf_uid: str
) -> None:
    latest_revision = await db_data.revision(
        release_key=release.key,
        number=str(revision_number),
    ).demand(storage.AccessError("Latest revision not found - Invalid state", status=500))
    if latest_revision.asfuid != asf_uid:
        raise exceptions.Conflict(
            f"The latest revision, {revision_number}, was created by somebody else. "
            "Specify a revision explicitly to start a vote on it."
        )
    # A workflow's upload carries the name of whoever started the run, who may not have seen it
    if await attestable.revision_made_by_workflow(release.safe_project_key, release.safe_version_key, revision_number):
        raise exceptions.Conflict(
            f"The latest revision, {revision_number}, was uploaded by a GitHub workflow. "
            "Specify a revision explicitly to start a vote on it."
        )


async def _vote_start_ensure_release_notes_used(data: models.api.VoteStartArgs, release: sql.Release) -> None:
    """Refuse release notes that would be dropped, as neither this email nor a second round one has them."""
    has_second_round = (
        (release.committee is not None) and release.committee.is_podling and (release.podling_thread_id is None)
    )
    if (data.body is not None) and (not has_second_round):
        raise exceptions.BadRequest("Release notes replace {{RELEASE_NOTES}} in the template, not in your own body")
    if release.expedited:
        template = construct.START_VOTE_EXPEDITED_DEFAULT
    else:
        template = (await construct.resolve_template(release, "start_vote")).body
    if construct.RELEASE_NOTES_VARIABLE not in template:
        raise exceptions.BadRequest("Release notes were given, but the template does not use {{RELEASE_NOTES}}")


async def _vote_start_subject_and_body(
    data: models.api.VoteStartArgs,
    release: sql.Release,
    asf_uid: str,
    revision_number: safe.RevisionNumber,
    vote_duration: int,
) -> tuple[str, str, str]:
    fullname = await _ldap_fullname(asf_uid)
    release_notes = data.release_notes or ""
    if release_notes.strip():
        await _vote_start_ensure_release_notes_used(data, release)
    if (data.subject is not None) and (data.body is not None):
        return data.subject, data.body, fullname
    subject_template = ""
    body_template = ""
    if data.subject is None:
        subject_template = (await interaction.release_settings(release)).policy_start_vote_subject
    if data.body is None:
        if release.expedited:
            body_template = construct.START_VOTE_EXPEDITED_DEFAULT
        else:
            body_template = (await construct.resolve_template(release, "start_vote")).body
    options = construct.StartVoteOptions(
        asfuid=asf_uid,
        fullname=fullname,
        project_key=data.project,
        version_key=data.version,
        revision_number=revision_number,
        vote_duration=(0 if release.expedited else vote_duration),
        release_notes=release_notes,
    )
    subject, body = await construct.start_vote_subject_and_body(subject_template, body_template, options)
    if data.subject is not None:
        subject = data.subject
    if data.body is not None:
        body = data.body
    return subject, body, fullname


async def _vote_tabulate_email_details(
    release: sql.Release,
    is_trusted: bool,
) -> models.tabulate.VoteDetails | None:
    latest_vote_task = await interaction.release_current_vote_task(release)
    if latest_vote_task is None:
        if is_trusted:
            return None
        raise exceptions.NotFound("No vote task found")
    task_mid = interaction.task_mid_get(latest_vote_task)
    task_recipient = interaction.task_recipient_get(latest_vote_task)
    async with storage.write() as write:
        wagp = write.as_general_public()
        archive_url = await wagp.cache.get_message_archive_url(task_mid, task_recipient)
    if archive_url is None:
        if is_trusted:
            return None
        raise exceptions.NotFound("No archive URL found")

    thread_id = archive_url.split("/")[-1]
    excluded_message_ids = None
    if is_trusted and (release.current_vote_seq is not None):
        excluded_message_ids = await interaction.ballot_receipt_message_ids(release.key, release.current_vote_seq)
    try:
        committee = await tabulate.vote_committee(thread_id, release)
        return await tabulate.vote_details(committee, thread_id, release, excluded_message_ids=excluded_message_ids)
    except (util.FetchError, ValueError) as e:
        if is_trusted:
            log.warning(f"Email tabulation unavailable for {release.key}: {e}")
            return None
        raise


async def _vote_tabulate_trusted(
    release: sql.Release,
    is_trusted: bool,
) -> tuple[list[models.api.TrustedBallotEntry] | None, models.api.TrustedVoteSummary | None, bool | None]:
    if not is_trusted:
        return None, None, None
    if release.committee is None:
        raise exceptions.InternalServerError(errors.RELEASE_NO_COMMITTEE)
    vote_seq = release.current_vote_seq
    if vote_seq is None:
        return None, None, None
    vote_round = interaction.trusted_vote_round(release)
    ballots = await interaction.ballots_for_resolution(release.key, vote_seq)
    trusted_ballot_details, summary = await interaction.trusted_ballot_details_from_ballots(
        release, ballots, vote_round
    )
    entries: list[models.api.TrustedBallotEntry] = []
    for detail in trusted_ballot_details:
        entries.append(
            models.api.TrustedBallotEntry(
                voter_asf_uid=detail.voter_asf_uid,
                voter_fullname=detail.voter_fullname,
                choice=detail.choice,
                comment=detail.comment,
                is_binding=detail.is_binding,
                vote_round=detail.vote_round,
                revision_number_at_cast=detail.revision_number_at_cast,
                receipt_message_id=detail.receipt_message_id,
                cast_at=detail.cast_at,
            )
        )
    passed = tabulate.binding_vote_passes(summary.binding_votes_yes, summary.binding_votes_no)
    return entries, _vote_tabulate_trusted_summary(summary), passed


def _vote_tabulate_trusted_summary(summary: interaction.TrustedVoteSummary) -> models.api.TrustedVoteSummary:
    return models.api.TrustedVoteSummary(
        binding_votes_yes=summary.binding_votes_yes,
        binding_votes_no=summary.binding_votes_no,
        binding_votes_abstain=summary.binding_votes_abstain,
        non_binding_votes_yes=summary.non_binding_votes_yes,
        non_binding_votes_no=summary.non_binding_votes_no,
        non_binding_votes_abstain=summary.non_binding_votes_abstain,
    )
