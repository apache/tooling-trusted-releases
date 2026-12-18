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
import datetime
import hashlib
import hmac
import json
import os
import pathlib
import re
import time
import urllib.parse
from typing import Any, Final

import aiofiles
import aiohttp
import dulwich.refs as refs
import jwt
import quart
import sqlalchemy.dialects.sqlite as sqlite

import atr.config as config
import atr.constants as constants
import atr.db as db
import atr.ldap as ldap
import atr.log as log
import atr.mail as mail
import atr.models.args as args
import atr.models.sql as sql
import atr.util as util

EVENTS: Final[tuple[str, ...]] = constants.GITHUB_TRUSTED_EVENTS
GO_TAG: Final[str] = "go_tag"
GO_TAG_WINDOW: Final = datetime.timedelta(hours=1)
REF_TYPES: Final[dict[str, str]] = {"branch": "heads", "tag": "tags"}
STARTER_REASON: Final[str] = "the starter is not a member of the repository's release team"
STARTER_REFUSAL: Final[str] = f"Automatically rejected: {STARTER_REASON}"
TEAMS: Final[dict[str, str]] = {"tooling": ldap.LDAP_TOOLING_SERVICE_BASE}
THRESHOLD: Final[int] = 2

_CALLBACK: Final = re.compile(
    r"https://api\.github\.com/repos/[^/]+/[^/]+/actions/runs/([0-9]+)/deployment_protection_rule"
)
_CHECK_NAME: Final = "ATR release"
_CHECK_POLL_SECONDS: Final = 30
_CHECK_POLL_TIMEOUT: Final = 120
_HTTP_TIMEOUT: Final = aiohttp.ClientTimeout(total=30, connect=10)
_PATTERN: Final = re.compile(r"(?:[^\[\]\\]|\[(?:0-9|a-z|A-Z|[A-Za-z0-9._])+\])+")
_SHARED_REPOSITORY_PREFIXES: Final[dict[str, dict[str, str]]] = {
    "tooling": {"apache/infrastructure-": ldap.LDAP_INFRASTRUCTURE_SERVICE_BASE}
}


async def active(data: db.Session, repository_id: int, go_tag: bool = False) -> sql.GateConfig | None:
    via = sql.validate_instrumented_attribute
    event = via(sql.GateConfig.event)
    query = data.gate_config(repository_id=repository_id, status=sql.GateStatus.APPROVED)
    query = query.where((event == GO_TAG) if go_tag else (event != GO_TAG))
    return await query.order_by(via(sql.GateConfig.decided).desc()).limit(1).get()


async def eligible(committee_key: str, repository: str) -> set[str]:
    members = {uid for base in team(committee_key, repository) for uid in await ldap.group_members(base)}
    return {uid for uid in members if await ldap.is_active(uid)}


def is_go_tag(row: sql.GateConfig | sql.GateRequest) -> bool:
    if isinstance(row, sql.GateConfig):
        return row.event == GO_TAG
    return row.run_id is None


async def lookup(repository: str) -> tuple[int, str]:
    token = await _installation_token(repository)
    found = await _github("GET", f"/repos/{repository}", token)
    return found["id"], found["full_name"]


def notify(data: db.Session, gate_obj: sql.GateConfig, request: sql.GateRequest) -> None:
    if not gate_obj.notify:
        return
    data.add(
        sql.Task(
            task_type=sql.TaskType.MESSAGE_SEND,
            task_args=_notice(gate_obj, request).as_task_args(),
            asf_uid=constants.SYSTEM_SERVICE_UID,
        )
    )


def notify_addresses(committee: sql.Committee) -> list[str]:
    return [f"private@{committee.list_domain}", *committee.mail_addresses]


def pattern_supported(pattern: str) -> bool:
    normal = str(pathlib.PurePosixPath(pattern)) == pattern
    return (_PATTERN.fullmatch(pattern) is not None) and (not pattern.endswith("**")) and normal


def repository_supported(committee_key: str, repository: str) -> bool:
    owner = f"apache/{committee_key}"
    prefixes = (f"{owner}-", *_SHARED_REPOSITORY_PREFIXES.get(committee_key, {}))
    return (repository == owner) or repository.startswith(prefixes)


def run_problem(gate_obj: sql.GateConfig, repository_id: int, run: dict[str, Any]) -> str | None:
    if run["repository"]["id"] != repository_id:
        return "the run is in another repository"
    if run["path"] != gate_obj.workflow:
        return f"the workflow is {run['path']}, not {gate_obj.workflow}"
    if run["event"] != gate_obj.event:
        return f"the event is {run['event']}, not {gate_obj.event}"
    if not pathlib.PurePosixPath(str(run["head_branch"])).full_match(gate_obj.ref_pattern):
        return f"the ref {run['head_branch']} does not match {gate_obj.ref_pattern}"
    return None


async def send_decision(request_id: int) -> int | None:
    async with db.session() as data:
        request = await data.gate_request(id=request_id).demand(RuntimeError(f"Gate request {request_id} not found"))
        gate_obj = await active(data, request.repository_id, is_go_tag(request))
    if gate_obj is None:
        raise RuntimeError(f"No gate covers repository {request.repository_id}")
    if request.run_id is None:
        try:
            async with asyncio.timeout(_CHECK_POLL_TIMEOUT):
                return await _send_tag_decision(gate_obj, request)
        except Exception as e:
            log.warning(f"Retrying delivery of the decision on gate request {request_id}: {type(e).__name__} {e}")
            return _CHECK_POLL_SECONDS
    if tally(request.decisions, await eligible(gate_obj.committee_key, gate_obj.repository)) != request.status:
        raise RuntimeError(f"The decision on gate request {request_id} no longer holds")
    token = await _installation_token(gate_obj.repository)
    run = await _github("GET", f"/repos/{gate_obj.repository}/actions/runs/{request.run_id}", token)
    if (run["run_attempt"] != request.run_attempt) or (run["status"] != "waiting"):
        raise RuntimeError(f"Run {request.run_id} is no longer waiting on attempt {request.run_attempt}")
    problem = run_problem(gate_obj, request.repository_id, run)
    if (problem is None) and (request.ref != f"refs/{REF_TYPES[gate_obj.ref_type]}/{run['head_branch']}"):
        problem = f"it was recorded as {request.ref}"
    if problem is not None:
        raise RuntimeError(f"Run {request.run_id} no longer passes the gate: {problem}")
    approved = request.status == sql.GateStatus.APPROVED
    deciders = ", ".join(f"{uid} (ASF)" for uid, approve in sorted(request.decisions.items()) if approve == approved)
    try:
        await _review(
            token, gate_obj, request.run_id, request.status.value, f"{request.status.value} in ATR by {deciders}"
        )
    except (aiohttp.ClientError, TimeoutError) as e:
        raise RuntimeError(f"Delivery of the decision on run {request.run_id} is uncertain: {e!r}") from e


def signature_valid(secret: str, body: bytes, header: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


async def tag_problem(gate_obj: sql.GateConfig, tag: str, head_sha: str) -> str | None:
    token = await _installation_token(gate_obj.repository)
    try:
        await _github("GET", f"/repos/{gate_obj.repository}/git/commits/{head_sha}", token)
    except aiohttp.ClientResponseError as e:
        if e.status != 404:
            raise
        return f"{head_sha} is not a commit in {gate_obj.repository}"
    if await _tag_exists(token, gate_obj.repository, tag):
        return f"The tag {tag} already exists in {gate_obj.repository}"
    return None


def tag_supported(tag: str, pattern: str) -> bool:
    ref = refs.Ref(f"refs/tags/{tag}".encode())
    return refs.check_ref_format(ref) and pathlib.PurePosixPath(tag).full_match(pattern)


def tally(decisions: dict[str, bool], eligible_uids: set[str]) -> sql.GateStatus:
    if not all(decisions.values()):
        return sql.GateStatus.REJECTED
    if len(eligible_uids.intersection(decisions)) >= THRESHOLD:
        return sql.GateStatus.APPROVED
    return sql.GateStatus.PENDING


def team(committee_key: str, repository: str) -> list[str]:
    shared = _SHARED_REPOSITORY_PREFIXES.get(committee_key, {})
    return [TEAMS[committee_key], *(base for prefix, base in shared.items() if repository.startswith(prefix))]


async def webhook() -> quart.Response:
    secret = config.get().GITHUB_APP_WEBHOOK_SECRET
    if (not secret) or (not config.get().GITHUB_APP_ID):
        return quart.Response(status=404)
    body = await quart.request.get_data(cache=True, as_text=False, parse_form_data=False)
    if not signature_valid(secret, body, quart.request.headers.get("X-Hub-Signature-256", "")):
        return quart.Response(status=401)
    if quart.request.headers.get("X-GitHub-Event") != "deployment_protection_rule":
        return quart.Response(status=204)
    quart.current_app.add_background_task(_record, json.loads(body))
    return quart.Response(status=202)


async def _github(method: str, path: str, token: str, body: dict[str, str] | None = None) -> Any:
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"}
    async with util.create_secure_session(timeout=_HTTP_TIMEOUT) as session:
        async with session.request(method, f"https://api.github.com{path}", headers=headers, json=body) as response:
            response.raise_for_status()
            if response.status == 204:
                return None
            return await response.json()


async def _installation_token(repository: str) -> str:
    conf = config.get()
    async with aiofiles.open(os.path.join(conf.STATE_DIR, "secrets", "curated", "github-app.pem")) as f:
        key = await f.read()
    now = int(time.time())
    app_jwt = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": conf.GITHUB_APP_ID}, key, algorithm="RS256")
    installation = await _github("GET", f"/repos/{repository}/installation", app_jwt)
    token = await _github("POST", f"/app/installations/{installation['id']}/access_tokens", app_jwt)
    return token["token"]


async def _marks(token: str, repository: str, head_sha: str) -> list[int]:
    query = urllib.parse.urlencode(
        {"app_id": config.get().GITHUB_APP_ID, "check_name": _CHECK_NAME, "filter": "all", "per_page": 100}
    )
    found = await _github("GET", f"/repos/{repository}/commits/{head_sha}/check-runs?{query}", token)
    return [run["id"] for run in found["check_runs"] if run["conclusion"] == "success"]


async def _may_start(gate_obj: sql.GateConfig, asf_uid: str | None) -> bool:
    if asf_uid is None:
        return False
    try:
        return asf_uid in await eligible(gate_obj.committee_key, gate_obj.repository)
    except ldap.UnavailableError:
        return False


def _notice(gate_obj: sql.GateConfig, request: sql.GateRequest) -> args.Send:
    if is_go_tag(request):
        return _notice_send(
            f"Approval needed: {gate_obj.repository} {request.ref}",
            f"A member of the release team asked ATR to allow the Go tag\n\n  {request.ref}\n\nin\n\n"
            f"  {gate_obj.repository}\n\nonce {THRESHOLD} members of its release team approve it in ATR.\n\n"
            f"Commit: {request.head_sha}\n\nReview it at:\n\n  {util.absolute_url('/gates')}\n",
            gate_obj.notify,
        )
    run_url = f"https://github.com/{gate_obj.repository}/actions/runs/{request.run_id}/attempts/{request.run_attempt}"
    subject = "Approval needed"
    opening = "GitHub is holding a run of"
    closing = f"until {THRESHOLD} members of its release team approve it in ATR."
    if request.status == sql.GateStatus.REJECTED:
        subject = "Automatically rejected"
        opening = "ATR automatically rejected a run of"
        closing = f"because {STARTER_REASON}."
    return _notice_send(
        f"{subject}: {gate_obj.repository} {request.ref}",
        (
            f"{opening}\n\n  {gate_obj.workflow}\n\nin\n\n  {gate_obj.repository}\n\n{closing}\n\n"
            f"Ref: {request.ref}\nCommit: {request.head_sha}\nStarted by: {request.actor} on GitHub\nRun: {run_url}\n\n"
            f"Review it at:\n\n  {util.absolute_url('/gates')}\n"
        ),
        gate_obj.notify,
    )


def _notice_send(subject: str, body: str, email_to: str) -> args.Send:
    return args.Send(
        email_sender=mail.NOREPLY_EMAIL_ADDRESS,
        email_to=email_to,
        subject=subject,
        body=body,
        in_reply_to=None,
        footer_category=mail.MailFooterCategory.AUTO,
    )


async def _record(payload: dict[str, Any]) -> None:
    repository_id = payload["repository"]["id"]
    async with db.session() as data:
        gate_obj = await active(data, repository_id)
    match = _CALLBACK.fullmatch(payload["deployment_callback_url"])
    if (gate_obj is None) or (match is None) or (payload["environment"].lower() != gate_obj.environment):
        log.warning(f"Ignoring a deployment protection rule request for repository {repository_id}")
        return
    run_id = int(match.group(1))
    token = await _installation_token(gate_obj.repository)
    run = await _github("GET", f"/repos/{gate_obj.repository}/actions/runs/{run_id}", token)
    if run["status"] == "completed":
        return
    problem = run_problem(gate_obj, repository_id, run) or await _ref_problem(token, gate_obj, run)
    if problem is not None:
        await _review(token, gate_obj, run_id, "rejected", f"ATR refused this run: {problem}")
        return
    try:
        actor_asf_uid = await ldap.github_to_apache(run["triggering_actor"]["id"])
    except ldap.LookupError, ldap.UnavailableError:
        actor_asf_uid = None
    allowed = await _may_start(gate_obj, actor_asf_uid)
    async with db.session() as data:
        inserted = await data.execute(
            sqlite.insert(sql.GateRequest)
            .values(
                repository_id=repository_id,
                run_id=run_id,
                run_attempt=run["run_attempt"],
                head_sha=run["head_sha"],
                ref=f"refs/{REF_TYPES[gate_obj.ref_type]}/{run['head_branch']}",
                actor=run["triggering_actor"]["login"],
                actor_asf_uid=actor_asf_uid,
                status=sql.GateStatus.PENDING if allowed else sql.GateStatus.REJECTED,
                decisions={},
            )
            .on_conflict_do_nothing()
            .returning(sql.GateRequest)
        )
        request = inserted.scalar_one_or_none()
        if request is not None:
            notify(data, gate_obj, request)
        await data.commit()
    if not allowed:
        await _review(token, gate_obj, run_id, "rejected", STARTER_REFUSAL)


async def _ref_problem(token: str, gate_obj: sql.GateConfig, run: dict[str, Any]) -> str | None:
    ref = f"refs/{REF_TYPES[gate_obj.ref_type]}/{urllib.parse.quote(run['head_branch'])}"
    try:
        commit = await _github("GET", f"/repos/{gate_obj.repository}/commits/{ref}", token)
    except aiohttp.ClientResponseError as e:
        if e.status != 422:
            raise
        return f"{run['head_branch']} is not a {gate_obj.ref_type}"
    if commit["sha"] != run["head_sha"]:
        return f"the {gate_obj.ref_type} {run['head_branch']} does not point at the run's commit"
    return None


async def _review(token: str, gate_obj: sql.GateConfig, run_id: int, state: str, comment: str) -> None:
    body = {"environment_name": gate_obj.environment, "state": state, "comment": comment}
    await _github("POST", f"/repos/{gate_obj.repository}/actions/runs/{run_id}/deployment_protection_rule", token, body)


async def _send_tag_decision(gate_obj: sql.GateConfig, request: sql.GateRequest) -> int | None:
    if (request.status != sql.GateStatus.APPROVED) or (request.decided is None):
        return None
    repository, tag = gate_obj.repository, request.ref.removeprefix("refs/tags/")
    token = await _installation_token(repository)
    expired = datetime.datetime.now(datetime.UTC) >= (request.decided + GO_TAG_WINDOW)
    if expired or await _tag_exists(token, repository, tag):
        await _withdraw(token, repository, request.head_sha)
        return None
    eligible_uids = await eligible(gate_obj.committee_key, repository)
    if (tally(request.decisions, eligible_uids) != request.status) or (not tag_supported(tag, gate_obj.ref_pattern)):
        await _withdraw(token, repository, request.head_sha)
        log.warning(f"Withdrew gate request {request.id}, which no longer passes the gate")
        return None
    if not await _marks(token, repository, request.head_sha):
        body = {"name": _CHECK_NAME, "head_sha": request.head_sha, "conclusion": "success"}
        await _github("POST", f"/repos/{repository}/check-runs", token, body)
    return _CHECK_POLL_SECONDS


async def _tag_exists(token: str, repository: str, tag: str) -> bool:
    try:
        await _github("GET", f"/repos/{repository}/git/ref/tags/{urllib.parse.quote(tag)}", token)
    except aiohttp.ClientResponseError as e:
        if e.status != 404:
            raise
        return False
    return True


async def _withdraw(token: str, repository: str, head_sha: str) -> None:
    for check_id in await _marks(token, repository, head_sha):
        await _github("PATCH", f"/repos/{repository}/check-runs/{check_id}", token, {"conclusion": "failure"})
