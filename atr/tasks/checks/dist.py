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
import hashlib
import pathlib
import re
import secrets
from typing import Any, Final

import aiofiles
import aiofiles.tempfile
import aiohttp

import atr.db as db
import atr.hashes as hashes
import atr.models.args as args
import atr.models.results as results
import atr.models.sql as sql
import atr.paths as paths
import atr.storage as storage
import atr.svn.catalog as svn_catalog
import atr.tasks.checks as checks
import atr.tasks.checks.hashing as hashing
import atr.tasks.checks.signature as signature
import atr.tasks.task as task
import atr.util as util

CHECK_VERSION: Final[str] = "1"
COMMITTER_CHECKER: Final[str] = "atr.tasks.checks.dist.signature_committer_mismatch"
FETCH_CHECKER: Final[str] = "atr.tasks.checks.dist.fetch"
HASHING_CHECKER: Final[str] = "atr.tasks.checks.dist.hashing"
SIGNATURE_CHECKER: Final[str] = "atr.tasks.checks.dist.signature"

# Files committed moments ago can take a while to reach the download servers
_ATTEMPTS: Final[int] = 12
_RETRY_SECONDS: Final[int] = 300
_CHUNK_SIZE: Final[int] = 65536
# Checksums and signatures are a few hundred bytes, so anything past this isn't one
_SMALL_FILE_LIMIT: Final[int] = 1024 * 1024
_ALGORITHMS_BY_SUFFIX: Final[dict[str, str]] = {
    ".md5": "md5",
    ".sha1": "sha1",
    ".sha256": "sha256",
    ".sha512": "sha512",
}
_ALGORITHMS_BY_LENGTH: Final[dict[int, str]] = {32: "md5", 40: "sha1", 64: "sha256", 128: "sha512"}
_LENGTHS_BY_ALGORITHM: Final[dict[str, int]] = {name: length for length, name in _ALGORITHMS_BY_LENGTH.items()}
# Release policy says new releases must not supply these
_WEAK_ALGORITHMS: Final[frozenset[str]] = frozenset({"md5", "sha1"})
_ABSENT_STATUSES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308, 404})
# The BSD form, as in "SHA256 (name) = value"
_BSD_LINE: Final[re.Pattern[str]] = re.compile(r"^\s*[A-Za-z0-9-]+\s*\((.*)\)\s*=\s*([0-9A-Fa-f]+)\s*$", re.MULTILINE)
# A sha512sum style line, value then name. Values are at least as long as an md5, which keeps out
# the short groups of a gpg --print-md listing
_LISTED_LINE: Final[re.Pattern[str]] = re.compile(r"^([0-9A-Fa-f]{32,})\s+\*?(\S.*?)\s*$", re.MULTILINE)
_HEX: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]+")


@dataclasses.dataclass(frozen=True)
class _Plan:
    # An artifact and the checksum and signature found beside it on the download servers
    artifact: sql.Artifact
    base_url: str
    checksum_path: str | None
    signature_path: str | None


class _TooLargeError(Exception):
    pass


class _UnavailableError(Exception):
    # A file the download servers couldn't serve, which may only not have arrived yet
    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"{url}: {reason}")
        self.url = url
        self.reason = reason


@checks.with_model(args.DistCheck)
async def check(task_args: args.DistCheck, *, task_id: int) -> results.DistCheck:
    async with db.session() as data:
        release = await data.release(project_key=str(task_args.project_key), version=str(task_args.version_key)).get()
        if release is None:
            return results.DistCheck(message="The release is no longer catalogued.")
        artifacts = await data.artifact(release_key=release.key, managed=False, _unannounced=True).all()
        current = await data.task(id=task_id).demand(RuntimeError("Dist check task not found"))
    progress = current.result if isinstance(current.result, results.DistCheck) else results.DistCheck()
    if release.committee is None:
        raise ValueError("Release has no committee")
    if release.is_archived:
        return results.DistCheck(message="The release has left dist, so there is nothing there to check.")
    on_dist = [artifact for artifact in artifacts if artifact.download_path_suffix is not None]
    if not on_dist:
        return results.DistCheck(message="The release has no files on dist to check.")
    # Until the last attempt a missing file defers the whole check, since it may still be on its
    # way. The last attempt records what it couldn't fetch instead
    last_attempt = (progress.attempts + 1) >= _ATTEMPTS
    async with util.create_secure_session(timeout=aiohttp.ClientTimeout(connect=30, sock_read=120)) as session:
        found, facts = await check_files(session, release.committee.key, on_dist, progress, last_attempt)
    async with storage.write_as_system(storage.WriteAsDistCheckService) as wadcs:
        await wadcs.checks_dist_record(task_args.project_key, task_args.version_key, CHECK_VERSION, found, facts)
    return results.DistCheck(
        attempts=progress.attempts, message=f"Checked {util.plural(len(on_dist), 'file')} from the download servers."
    )


async def check_files(
    session: aiohttp.ClientSession,
    committee_key: str,
    artifacts: list[sql.Artifact],
    progress: results.DistCheck,
    last_attempt: bool,
    expiry_at: datetime.datetime | None = None,
) -> tuple[list[storage.writers.checks.DistResult], list[storage.writers.checks.DistArtifactFacts]]:
    """Check the files of a release on the download servers, deferring for any not there yet
    unless this is the last attempt. Keys are judged expired by expiry_at, or by now."""
    facts: list[storage.writers.checks.DistArtifactFacts] = []
    plans, found = await _plans(session, artifacts, progress, last_attempt)
    for plan in plans:
        try:
            plan_found, plan_facts = await _artifact(session, committee_key, plan, expiry_at)
        except _UnavailableError as e:
            _defer_unless_last(progress, last_attempt, e)
            plan_found, plan_facts = [_unavailable(plan.artifact, e)], None
        found.extend(plan_found)
        if plan_facts is not None:
            facts.append(plan_facts)
    return found, facts


async def _artifact(
    session: aiohttp.ClientSession, committee_key: str, plan: _Plan, expiry_at: datetime.datetime | None
) -> tuple[list[storage.writers.checks.DistResult], storage.writers.checks.DistArtifactFacts]:
    # Hash and signature findings for one artifact, fetched with its checksum and signature into
    # a directory of its own which goes once they're read
    artifact = plan.artifact
    checksum: str | None = None
    if plan.checksum_path is not None:
        try:
            checksum = await _fetch_text(session, f"{plan.base_url}/{plan.checksum_path}")
        except _TooLargeError:
            # Too big to be a checksum, so it's read as one with nothing in it
            checksum = ""
    expected = (
        _expected(plan.checksum_path, checksum, artifact.artifact_path)
        if (plan.checksum_path is not None) and (checksum is not None)
        else None
    )
    algorithms = {"sha3_256"} | ({expected[0]} if (expected is not None) else set())
    unsigned = storage.writers.checks.DistArtifactFacts(artifact.artifact_path, None, plan.checksum_path, None, None)
    async with aiofiles.tempfile.TemporaryDirectory(dir=paths.get_tmp_dir()) as directory:
        artifact_file = pathlib.Path(directory) / "artifact"
        digests = await _fetch_file(session, f"{plan.base_url}/{artifact.artifact_path}", artifact_file, algorithms)
        found = [_hash_result(artifact, plan.checksum_path, checksum, expected, digests)]
        if plan.signature_path is None:
            found.append(_result(artifact, SIGNATURE_CHECKER, sql.CheckResultStatus.BLOCKER, "No signature file", {}))
            return found, unsigned
        signature_file = pathlib.Path(directory) / "artifact.asc"
        signature_url = f"{plan.base_url}/{plan.signature_path}"
        try:
            await _fetch_file(session, signature_url, signature_file, set(), _SMALL_FILE_LIMIT)
        except _TooLargeError:
            message = "Malformed signature file"
            found.append(_result(artifact, SIGNATURE_CHECKER, sql.CheckResultStatus.BLOCKER, message, {}))
            return found, unsigned
        signature_found, fingerprint = await _signature(
            committee_key, artifact, plan.signature_path, artifact_file, signature_file, expiry_at
        )
        signature_sha3 = await hashes.file_sha3(str(signature_file))
    facts = storage.writers.checks.DistArtifactFacts(
        artifact.artifact_path, plan.signature_path, plan.checksum_path, fingerprint, signature_sha3
    )
    return found + signature_found, facts


def _defer_unless_last(progress: results.DistCheck, last_attempt: bool, error: _UnavailableError) -> None:
    if last_attempt:
        return
    progress.attempts += 1
    progress.message = f"Waiting for {error.url} to reach the download servers ({error.reason})."
    raise task.DeferredError(seconds=_RETRY_SECONDS, result=progress) from error


async def _exists(session: aiohttp.ClientSession, url: str) -> bool:
    try:
        async with session.head(url, allow_redirects=False) as response:
            # The download servers send a missing .asc, .sha256 or .sha512 on to archive.apache.org
            # without asking whether it's there, so a redirect means the file isn't here
            if response.status in _ABSENT_STATUSES:
                return False
            _raise_for_status(url, response)
    except (TimeoutError, aiohttp.ClientError) as e:
        raise _UnavailableError(url, str(e) or type(e).__name__) from e
    return True


def _expected(checksum_path: str, text: str, artifact_name: str) -> tuple[str, str] | None:
    # The algorithm and value a checksum file gives, from its suffix where that names one and from
    # the length of the value where it doesn't
    suffix = pathlib.PurePosixPath(checksum_path).suffix.lower()
    if suffix == ".mds":
        return _mds_expected(text)
    text = text.replace("\r", "")
    listed = _listed_expected(text, artifact_name)
    value = listed if (listed is not None) else hashing.expected_hash_extract(text, artifact_name)
    if not value:
        return None
    value = value.lower()
    if not _HEX.fullmatch(value):
        return None
    algorithm = _ALGORITHMS_BY_SUFFIX.get(suffix) or _ALGORITHMS_BY_LENGTH.get(len(value))
    if (algorithm is None) or (len(value) != _LENGTHS_BY_ALGORITHM[algorithm]):
        return None
    return algorithm, value


async def _fetch_file(
    session: aiohttp.ClientSession,
    url: str,
    target: pathlib.Path,
    algorithms: set[str],
    limit: int | None = None,
) -> dict[str, str]:
    # Stream a file to disk, hashing it on the way
    digests = {name: hashlib.new(name, usedforsecurity=False) for name in algorithms}
    written = 0
    try:
        async with session.get(url, allow_redirects=False) as response:
            _raise_for_status(url, response)
            async with aiofiles.open(target, "wb") as f:
                async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
                    written += len(chunk)
                    if (limit is not None) and (written > limit):
                        raise _TooLargeError(url)
                    for digest in digests.values():
                        digest.update(chunk)
                    await f.write(chunk)
    except (TimeoutError, aiohttp.ClientError) as e:
        raise _UnavailableError(url, str(e) or type(e).__name__) from e
    return {name: digest.hexdigest() for name, digest in digests.items()}


async def _fetch_text(session: aiohttp.ClientSession, url: str) -> str:
    body = bytearray()
    try:
        async with session.get(url, allow_redirects=False) as response:
            _raise_for_status(url, response)
            async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
                body.extend(chunk)
                if len(body) > _SMALL_FILE_LIMIT:
                    raise _TooLargeError(url)
    except (TimeoutError, aiohttp.ClientError) as e:
        raise _UnavailableError(url, str(e) or type(e).__name__) from e
    return body.decode("utf-8", errors="replace")


async def _first_existing(session: aiohttp.ClientSession, base_url: str, candidates: list[str]) -> str | None:
    for candidate in dict.fromkeys(candidates):
        if await _exists(session, f"{base_url}/{candidate}"):
            return candidate
    return None


def _hash_result(
    artifact: sql.Artifact,
    checksum_path: str | None,
    checksum: str | None,
    expected: tuple[str, str] | None,
    digests: dict[str, str],
) -> storage.writers.checks.DistResult:
    blocker = sql.CheckResultStatus.BLOCKER
    data: dict[str, Any] = {"checksum_path": checksum_path, "artifact_sha3_256": digests["sha3_256"]}
    if checksum is None:
        return _result(artifact, HASHING_CHECKER, blocker, "No checksum file", data)
    if expected is None:
        return _result(artifact, HASHING_CHECKER, blocker, "Malformed checksum file", data)
    algorithm, expected_value = expected
    computed = digests[algorithm]
    data |= {"algorithm": algorithm, "computed_hash": computed, "expected_hash": expected_value}
    if not secrets.compare_digest(computed, expected_value):
        return _result(artifact, HASHING_CHECKER, blocker, f"Hash ({algorithm}) mismatch", data)
    if algorithm in _WEAK_ALGORITHMS:
        message = f"Hash ({algorithm}) matches, but {algorithm} is no longer accepted"
        return _result(artifact, HASHING_CHECKER, sql.CheckResultStatus.CONCERN, message, data)
    return _result(artifact, HASHING_CHECKER, sql.CheckResultStatus.NOTE, f"Hash ({algorithm}) matches", data)


def _listed_expected(text: str, artifact_name: str) -> str | None:
    # The value a file listing names and values gives for the artifact. A file can list a whole
    # release, so the line naming the artifact is the one taken, and a lone line is taken whatever
    # it names. None where the file isn't a listing. A listing that leaves the artifact out gives
    # the empty string, which reads as malformed
    entries = [(name, value) for name, value in _BSD_LINE.findall(text)]
    entries += [(name, value) for value, name in _LISTED_LINE.findall(text)]
    if not entries:
        return None
    for name, value in entries:
        if pathlib.PurePosixPath(name.strip()).name == artifact_name:
            return value
    return entries[0][1] if (len(entries) == 1) else ""


def _mds_expected(text: str) -> tuple[str, str] | None:
    # gpg --print-mds lists one value per algorithm, each wrapped over lines in spaced groups.
    # The strongest one there is used
    for algorithm in ("sha512", "sha256", "sha1", "md5"):
        match = re.search(rf"\b{algorithm.upper()}\s*=\s*([0-9A-Fa-f\s]+)", text)
        if match is None:
            continue
        length = _LENGTHS_BY_ALGORITHM[algorithm]
        # The run of hex can reach into the next line's file name, so it's cut to length
        value = re.sub(r"\s", "", match.group(1))[:length].lower()
        if len(value) == length:
            return algorithm, value
    return None


async def _plan(session: aiohttp.ClientSession, artifact: sql.Artifact) -> _Plan:
    # The row names the checksum and signature the catalogue saw, but they can follow the artifact
    # in a later commit, so any it doesn't name are looked for beside it
    if artifact.download_path_suffix is None:
        raise ValueError(f"{artifact.artifact_path} has no directory on dist")
    base_url = paths.downloads_url(artifact.download_path_suffix)
    artifact_url = f"{base_url}/{artifact.artifact_path}"
    if not await _exists(session, artifact_url):
        raise _UnavailableError(artifact_url, "HTTP 404")
    # Looked for in the order the catalogue pairs them, strongest first
    checksums = [f"{artifact.artifact_path}{suffix}" for suffix in svn_catalog.CHECKSUM_SUFFIXES]
    signatures = [f"{artifact.artifact_path}{suffix}" for suffix in svn_catalog.SIGNATURE_SUFFIXES]
    named_checksum = [artifact.checksum_path] if artifact.checksum_path else []
    named_signature = [artifact.signature_path] if artifact.signature_path else []
    return _Plan(
        artifact=artifact,
        base_url=base_url,
        checksum_path=await _first_existing(session, base_url, named_checksum + checksums),
        signature_path=await _first_existing(session, base_url, named_signature + signatures),
    )


async def _plans(
    session: aiohttp.ClientSession, artifacts: list[sql.Artifact], progress: results.DistCheck, last_attempt: bool
) -> tuple[list[_Plan], list[storage.writers.checks.DistResult]]:
    # Every file is looked for before any is downloaded, so one that hasn't arrived yet defers
    # the check without the others being fetched again on each attempt
    plans: list[_Plan] = []
    found: list[storage.writers.checks.DistResult] = []
    for artifact in artifacts:
        try:
            plan = await _plan(session, artifact)
            if (plan.checksum_path is None) or (plan.signature_path is None):
                companion = "checksum" if (plan.checksum_path is None) else "signature"
                waiting = _UnavailableError(f"{plan.base_url}/{artifact.artifact_path}", f"no {companion} beside it")
                _defer_unless_last(progress, last_attempt, waiting)
            plans.append(plan)
        except _UnavailableError as e:
            _defer_unless_last(progress, last_attempt, e)
            found.append(_unavailable(artifact, e))
    return plans, found


def _raise_for_status(url: str, response: aiohttp.ClientResponse) -> None:
    if response.status != 200:
        raise _UnavailableError(url, f"HTTP {response.status}")


def _result(
    artifact: sql.Artifact, checker: str, status: sql.CheckResultStatus, message: str, data: dict[str, Any]
) -> storage.writers.checks.DistResult:
    return storage.writers.checks.DistResult(
        checker=checker, primary_rel_path=artifact.artifact_path, status=status, message=message, data=data
    )


async def _signature(
    committee_key: str,
    artifact: sql.Artifact,
    signature_path: str,
    artifact_file: pathlib.Path,
    signature_file: pathlib.Path,
    expiry_at: datetime.datetime | None,
) -> tuple[list[storage.writers.checks.DistResult], str | None]:
    # The findings, and the fingerprint of the key that made the signature where it verifies
    committer = {artifact.svn_committer} if artifact.svn_committer else set()
    outcome = await signature.verify(
        committee_key, artifact.project_key, str(artifact_file), str(signature_file), committer, expiry_at=expiry_at
    )
    data = {**outcome, "signature_path": signature_path}
    if outcome.get("error_kind") == "unknown_key":
        # A PMC's KEYS file can hold keys that were never added to ATR
        return [_result(artifact, SIGNATURE_CHECKER, sql.CheckResultStatus.CONCERN, "Unknown signing key", data)], None
    if (error := outcome.get("error")) or (not outcome.get("verified")):
        message = error if isinstance(error, str) else "No valid signature found"
        return [_result(artifact, SIGNATURE_CHECKER, sql.CheckResultStatus.BLOCKER, message, data)], None
    found = [_result(artifact, SIGNATURE_CHECKER, sql.CheckResultStatus.NOTE, "Signature verified successfully", data)]
    # Only a known committer can be compared with the signer
    if committer and (not outcome.get("signer_is_uploader")):
        message = "The artifact was not committed by the owner of the signing key"
        concern = {**data, "committer": artifact.svn_committer}
        found.append(_result(artifact, COMMITTER_CHECKER, sql.CheckResultStatus.CONCERN, message, concern))
    return found, str(outcome["fingerprint"])


def _unavailable(artifact: sql.Artifact, error: _UnavailableError) -> storage.writers.checks.DistResult:
    message = f"Could not fetch {error.url} from the download servers ({error.reason})"
    return _result(artifact, FETCH_CHECKER, sql.CheckResultStatus.EXCEPTION, message, {"url": error.url})
