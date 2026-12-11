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
from typing import Final

import aiohttp

import atr.db as db
import atr.keyserver as keyserver
import atr.models.args as args
import atr.models.results as results
import atr.models.sql as sql
import atr.paths as paths
import atr.storage as storage
import atr.tasks.checks as checks
import atr.tasks.task as task

_POLL_SECONDS: Final = 120
_UNRESOLVED: Final[frozenset[str]] = frozenset({"checking", "uploading"})


@dataclasses.dataclass(frozen=True)
class Run:
    release_key: str
    project_key: str
    committee_key: str
    draft: bool
    deadline: datetime.datetime


@checks.with_model(args.KeyserverUpload)
async def upload(task_args: args.KeyserverUpload, *, task_id: int) -> results.KeyserverUpload:
    async with db.session() as data:
        current = await data.task(id=task_id).demand(RuntimeError("Keyserver upload task not found"))
        previous = current.result if isinstance(current.result, results.KeyserverUpload) else None
        deadline = current.added + keyserver.TASK_LIFETIME
        if _now() >= deadline:
            return _expired(previous)
        release = await data.release(
            project_key=str(task_args.project_key),
            version=str(task_args.version_key),
            _committee=True,
            _project_release_policy=True,
        ).get()
        if release is None:
            return results.KeyserverUpload(message="The release no longer exists.")
        if (stopped := await _stopped(data, release, task_args)) is not None:
            return results.KeyserverUpload(message=stopped)
        bundles = await keyserver.selected_bundles(paths.release_directory(release).path, release)
        committee_key = release.project.committee_key or ""
        found = await keyserver.scan(data, committee_key, bundles)
    if (previous is not None) and (previous.revision_number != release.latest_revision_number):
        previous = previous.model_copy(update={"keys": [key for key in previous.keys if key.state != "failed"]})
    run = Run(
        release_key=release.key,
        project_key=release.project_key,
        committee_key=committee_key,
        draft=release.phase == sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
        deadline=deadline,
    )
    keys = await _keys(found, previous, run)
    checkpoint = results.KeyserverUpload(revision_number=release.latest_revision_number, keys=keys)
    if not any(key.state in _UNRESOLVED for key in keys):
        return checkpoint
    remaining = int((deadline - _now()).total_seconds())
    if remaining <= 0:
        return _expired(checkpoint)
    raise task.DeferredError(seconds=min(_POLL_SECONDS, remaining), result=checkpoint)


def _expired(previous: results.KeyserverUpload | None) -> results.KeyserverUpload:
    message = f"ATR stopped after an hour without seeing every key on {keyserver.HOST}."
    if previous is None:
        return results.KeyserverUpload(message=message)
    keys = [
        key.model_copy(update={"state": "failed", "reason": message}) if (key.state in _UNRESOLVED) else key
        for key in previous.keys
    ]
    return results.KeyserverUpload(revision_number=previous.revision_number, keys=keys, message=message)


def _failed(fingerprint: str, reason: str) -> results.KeyserverKey:
    return results.KeyserverKey(fingerprint=fingerprint, state="failed", since=_now().isoformat(), reason=reason)


async def _key(
    session: aiohttp.ClientSession,
    signer: keyserver.Signer,
    visibility: keyserver.Visibility,
    previous: results.KeyserverKey | None,
    run: Run,
) -> results.KeyserverKey:
    fingerprint = signer.certificate.fingerprint
    if (previous is not None) and (previous.state == "failed"):
        return previous
    digest = keyserver.certificate_digest(signer.certificate)
    if digest is None:
        return _failed(fingerprint, "ATR could not read its copy of this key.")
    async with db.session() as data:
        record = await keyserver.record_get(data, fingerprint)
    match visibility:
        case keyserver.Visibility.VISIBLE if (record is None) or (record.digest == digest) or (not run.draft):
            return _state(fingerprint, "visible", previous)
        case keyserver.Visibility.UNCERTAIN:
            unresolved = previous.state if ((previous is not None) and (previous.state in _UNRESOLVED)) else "checking"
            return _state(fingerprint, unresolved, previous)
        case keyserver.Visibility.MISSING if (
            (record is not None) and (record.digest == digest) and ((_now() - record.accepted) < keyserver.RESEND_AFTER)
        ):
            return _state(fingerprint, "uploading", previous)
    return await _send(session, signer, digest, record, run)


async def _keys(
    found: keyserver.Scan, previous: results.KeyserverUpload | None, run: Run
) -> list[results.KeyserverKey]:
    if not found.signers:
        return []
    states = {key.fingerprint: key for key in previous.keys} if (previous is not None) else {}
    lookups = {fingerprint: signer.lookup_fingerprints() for fingerprint, signer in found.signers.items()}
    async with keyserver.session() as session:
        visibility = await keyserver.lookup_round(session, lookups)
        return [
            await _key(session, signer, visibility[fingerprint], states.get(fingerprint), run)
            for fingerprint, signer in sorted(found.signers.items())
        ]


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


async def _publication_current(data: db.Session, release: sql.Release, publish_task_id: int) -> bool:
    publication = await data.task(id=publish_task_id).get()
    if (publication is None) or (release.phase != sql.ReleasePhase.RELEASE_PREVIEW):
        return False
    identity = args.SvnPublish.model_validate(publication.task_args)
    return release.latest_revision_number == str(identity.revision_number)


async def _send(
    session: aiohttp.ClientSession,
    signer: keyserver.Signer,
    digest: str,
    record: keyserver.Record | None,
    run: Run,
) -> results.KeyserverKey:
    fingerprint = signer.certificate.fingerprint
    if ((record is None) or (record.digest != digest)) and (not await keyserver.verify(signer)):
        count = len(signer.signatures)
        checked = f"ATR checked {min(count, keyserver.VERIFY_ATTEMPTS)} of {count} signatures by this key"
        return _failed(fingerprint, f"{checked} and none verified, so ATR didn't upload it.")
    async with db.session() as data:
        eligible = await keyserver.eligible(
            data, run.release_key, run.project_key, run.committee_key, signer.certificate
        )
    if not eligible:
        return _failed(fingerprint, "The key or the project setting changed, so ATR didn't upload it.")
    if _now() >= run.deadline:
        return _state(fingerprint, "uploading", None)
    reply = await keyserver.upload(session, signer.certificate)
    if reply.accepted:
        async with db.session() as data:
            await keyserver.record_set(data, fingerprint, digest, reply)
        storage.audit(
            action="keyserver_upload",
            keyserver=keyserver.HOST,
            project_key=run.project_key,
            fingerprint=fingerprint,
            digest=digest,
            reply=reply.value,
        )
        return _state(fingerprint, "uploading", None)
    if reply == keyserver.Reply.INVALID:
        return _failed(fingerprint, f"{keyserver.HOST} refused the key as invalid.")
    reason = f"{keyserver.HOST} gave no clear answer, so ATR will look again."
    return results.KeyserverKey(fingerprint=fingerprint, state="uploading", since=_now().isoformat(), reason=reason)


def _state(fingerprint: str, state: str, previous: results.KeyserverKey | None) -> results.KeyserverKey:
    since = previous.since if ((previous is not None) and (previous.state == state)) else _now().isoformat()
    return results.KeyserverKey.model_validate({"fingerprint": fingerprint, "state": state, "since": since})


async def _stopped(data: db.Session, release: sql.Release, task_args: args.KeyserverUpload) -> str | None:
    if release.phase == sql.ReleasePhase.RELEASE:
        return "The release has been announced."
    if not await keyserver.enabled(data, release.project_key):
        return "Keyserver uploads are off for this project."
    if await keyserver.held(data, release):
        return "Keyserver requests are held until the embargoed release is published to SVN."
    publish_task_id = task_args.publish_task_id
    if (publish_task_id is not None) and (not await _publication_current(data, release, publish_task_id)):
        return "The published revision is no longer the current one."
    return None
