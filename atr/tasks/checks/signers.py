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

import uuid
from typing import Any, Final

import atr.db as db
import atr.errors as errors
import atr.keyserver as keyserver
import atr.models.results as results
import atr.models.sql as sql
import atr.tasks.checks as checks

CHECK_VERSION: Final = "1"


def cache_key(release: sql.Release, revision: str, rel_path: str) -> dict[str, Any]:
    return {
        "checker": checks.function_key(check),
        "version": CHECK_VERSION,
        "release": release.key,
        "revision": revision,
        "path": rel_path,
        "nonce": uuid.uuid4().hex,
    }


async def check(args: checks.FunctionArguments) -> results.Results | None:
    recorder = await args.recorder(CHECK_VERSION)
    if args.primary_rel_path is None:
        return None
    async with db.session() as data:
        release = await data.release(
            project_key=str(args.project_key),
            version=str(args.version_key),
            _committee=True,
            _project_release_policy=True,
        ).demand(RuntimeError(errors.RELEASE_NOT_FOUND))
        enabled = await keyserver.enabled(data, release.project_key)
        held = await keyserver.held(data, release)
    if not enabled:
        await recorder.note("Keyserver uploads are off for this project, so this bundle wasn't checked", {})
        return None
    if held:
        await recorder.note(
            f"Requests to {keyserver.HOST} are held until the embargoed release is published to SVN", {}
        )
        return None
    base = recorder.abs_path_base().path
    bundle = base / str(args.primary_rel_path)
    if bundle not in await keyserver.selected_bundles(base, release):
        await recorder.note("The maven tag doesn't deliver this bundle to Maven Central, so it wasn't checked", {})
        return None
    async with db.session() as data:
        found = await keyserver.scan(data, release.project.committee_key or "", [bundle])
    await _record_problems(recorder, found, release.project.committee_key or "")
    if found.signers:
        await _record_signers(recorder, found, release)
    return None


async def _record_problems(recorder: checks.Recorder, found: keyserver.Scan, committee_key: str) -> None:
    for problem in found.problems:
        await recorder.concern(f"ATR could not read the signatures in this bundle, {problem}", {"problem": problem})
    if (not found.problems) and (found.signatures == 0):
        await recorder.concern("ATR found no readable signature in this bundle", {})
    if found.skipped:
        await recorder.concern(
            f"ATR skipped {found.skipped} signatures in this bundle that it could not read",
            {"skipped": found.skipped},
        )
    for issuer in sorted(found.unlinked):
        await recorder.concern(
            f"Signatures in this bundle were made by {issuer.upper()}, which is not one of the {committee_key} "
            f"committee's keys in ATR, so ATR can't upload it. Maven Central will reject the bundle unless the key "
            "is on a public keyserver",
            {"issuer": issuer},
        )
    for issuer in sorted(found.ambiguous):
        await recorder.concern(
            f"The key ID {issuer.upper()} matches more than one of the committee's keys, so ATR can't tell which to "
            "upload",
            {"issuer": issuer},
        )


async def _record_signers(recorder: checks.Recorder, found: keyserver.Scan, release: sql.Release) -> None:
    lookups = {fingerprint: signer.lookup_fingerprints() for fingerprint, signer in found.signers.items()}
    async with keyserver.session() as session:
        visibility = await keyserver.lookup_round(session, lookups)
    states: dict[str, str] = {}
    async with db.session() as data:
        for fingerprint, signer in found.signers.items():
            record = await keyserver.record_get(data, fingerprint)
            digest = keyserver.certificate_digest(signer.certificate)
            states[fingerprint] = "unreadable" if (digest is None) else _state(visibility[fingerprint], record, digest)
    task_id = None
    if any(state in {"changed", "missing", "uncertain"} for state in states.values()):
        task_id = await keyserver.queue_upload(release.project_key, release.version)
    for fingerprint, state in sorted(states.items()):
        if state == "unreadable":
            await recorder.concern(
                f"ATR could not read its copy of key {fingerprint.upper()}", {"fingerprint": fingerprint}
            )
            continue
        await recorder.note(_message(fingerprint, state, task_id), {"fingerprint": fingerprint, "state": state})


def _message(fingerprint: str, state: str, task_id: int | None) -> str:
    key = f"Key {fingerprint.upper()}"
    match state:
        case "found":
            return f"{key} is on {keyserver.HOST}"
        case "changed":
            return (
                f"{key} is on {keyserver.HOST}, but has changed since ATR uploaded it, "
                f"so ATR is uploading it again (task {task_id})"
            )
        case "missing":
            return f"{key} was not on {keyserver.HOST} when checked, so ATR is uploading it (task {task_id})"
        case _:
            return f"{keyserver.HOST} gave mixed answers for {key}, so ATR is looking again (task {task_id})"


def _state(visibility: keyserver.Visibility, record: keyserver.Record | None, digest: str) -> str:
    match visibility:
        case keyserver.Visibility.VISIBLE:
            return "found" if ((record is None) or (record.digest == digest)) else "changed"
        case keyserver.Visibility.MISSING:
            return "missing"
        case keyserver.Visibility.UNCERTAIN:
            return "uncertain"
