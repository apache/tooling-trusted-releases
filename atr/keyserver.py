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
import dataclasses
import datetime
import enum
import hashlib
import json
import pathlib
import struct
import uuid
import zipfile
import zlib
from typing import IO, Any, Final

import aiohttp
import openpgp
import sqlalchemy
import sqlmodel

import atr.config as config
import atr.constants as constants
import atr.db as db
import atr.db.interaction as interaction
import atr.models.args as args
import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths
import atr.pgp as pgp
import atr.util as util

HOST: Final = "keyserver.ubuntu.com"
RESEND_AFTER: Final = datetime.timedelta(hours=1)
TASK_LIFETIME: Final = datetime.timedelta(hours=1)
VERIFY_ATTEMPTS: Final = 20

_ARMOR_HEADER: Final = b"BEGIN PGP PUBLIC KEY BLOCK"
_CHUNK_BYTES: Final = 1024 * 1024
_END_RECORD: Final = b"PK\x05\x06"
_END_RECORD_BYTES: Final = 22
_LOOKUP_ATTEMPTS: Final = 5
_LOOKUP_BUDGET_SECONDS: Final = 60
_LOOKUP_PREFIX_BYTES: Final = 64
_MAX_CENTRAL_DIRECTORY_BYTES: Final = 8 * 1024 * 1024
_MAX_REPLY_BYTES: Final = 65536
_MAX_SIGNATURE_BYTES: Final = 65536
_MAX_SIGNATURE_MEMBERS: Final = 10_000
_MAX_SIGNATURE_TOTAL_BYTES: Final = 16 * 1024 * 1024
_RECORD_NAMESPACE: Final = "keyserver_upload"
_TAG: Final = "maven"
_TIMEOUT: Final = aiohttp.ClientTimeout(total=10, connect=5)
_TRANSIENT_STATUSES: Final = frozenset({408, 429})
_ZIP64_LOCATOR: Final = b"PK\x06\x07"
_ZIP64_LOCATOR_BYTES: Final = 20
_END_RECORD_SEARCH_BYTES: Final = _ZIP64_LOCATOR_BYTES + _END_RECORD_BYTES + 65535
_ZIP_ERRORS: Final = (OSError, EOFError, NotImplementedError, ValueError, zipfile.BadZipFile, zlib.error)


class Reply(enum.StrEnum):
    INSERTED = "inserted"
    UPDATED = "updated"
    IGNORED = "ignored"
    INVALID = "invalid"
    UNKNOWN = "unknown"

    @property
    def accepted(self) -> bool:
        return self in {Reply.INSERTED, Reply.UPDATED, Reply.IGNORED}


class Visibility(enum.Enum):
    VISIBLE = "visible"
    MISSING = "missing"
    UNCERTAIN = "uncertain"


@dataclasses.dataclass(frozen=True)
class Record:
    digest: str
    reply: str
    accepted: datetime.datetime


@dataclasses.dataclass(frozen=True)
class Signed:
    bundle: pathlib.Path
    member: str
    issuer: str


@dataclasses.dataclass
class Signer:
    certificate: sql.SigningCertificate
    fingerprints: set[str] = dataclasses.field(default_factory=set)
    signatures: list[Signed] = dataclasses.field(default_factory=list)

    def lookup_fingerprints(self) -> frozenset[str]:
        return frozenset({self.certificate.fingerprint, *self.fingerprints})


@dataclasses.dataclass
class Scan:
    signers: dict[str, Signer] = dataclasses.field(default_factory=dict)
    unlinked: set[str] = dataclasses.field(default_factory=set)
    ambiguous: set[str] = dataclasses.field(default_factory=set)
    problems: list[str] = dataclasses.field(default_factory=list)
    skipped: int = 0
    signatures: int = 0


def certificate_digest(certificate: sql.SigningCertificate) -> str | None:
    try:
        return hashlib.sha3_256(b"".join(pgp.certificate_spans(_armor(certificate)))).hexdigest()
    except ValueError:
        return None


async def eligible(
    data: db.Session, release_key: str, project_key: str, committee_key: str, certificate: sql.SigningCertificate
) -> bool:
    if not await enabled(data, project_key):
        return False
    release = await data.release(key=release_key).get()
    if (release is None) or (release.phase == sql.ReleasePhase.RELEASE):
        return False
    via = sql.validate_instrumented_attribute
    statement = (
        sqlmodel.select(sql.SigningCertificate)
        .join(sql.KeyLink, via(sql.KeyLink.key_fingerprint) == via(sql.SigningCertificate.fingerprint))
        .where(
            via(sql.SigningCertificate.fingerprint) == certificate.fingerprint,
            via(sql.SigningCertificate.deleted).is_(None),
            via(sql.KeyLink.committee_key) == committee_key,
            via(sql.KeyLink.svn_removed_flagged).is_(None),
        )
    )
    current = (await data.execute(statement)).scalar_one_or_none()
    return (current is not None) and (certificate_digest(current) == certificate_digest(certificate))


async def enabled(data: db.Session, project_key: str) -> bool:
    if config.is_dev_environment():
        return False
    options = await data.project_security_options(project_key=project_key).get()
    return (options is not None) and options.keyserver_upload


async def held(data: db.Session, release: sql.Release) -> bool:
    if not release.is_embargoed:
        return False
    if config.svn_publish_kind() is not config.SvnPublishKind.ASF_DISTRIBUTION:
        return True
    return await interaction.release_distribution_checks_held(release, data)


async def lookup_round(session: aiohttp.ClientSession, keys: dict[str, frozenset[str]]) -> dict[str, Visibility]:
    answers: dict[str, list[bool | None]] = {
        fingerprint: [] for fingerprints in keys.values() for fingerprint in fingerprints
    }
    fingerprints = sorted(answers)
    try:
        async with asyncio.timeout(_LOOKUP_BUDGET_SECONDS):
            for _ in range(_LOOKUP_ATTEMPTS):
                found = await asyncio.gather(*(_lookup_once(session, fingerprint) for fingerprint in fingerprints))
                for fingerprint, answer in zip(fingerprints, found, strict=True):
                    answers[fingerprint].append(answer)
    except TimeoutError:
        pass
    seen = {fingerprint: _fingerprint_visibility(found) for fingerprint, found in answers.items()}
    return {
        key: _key_visibility([seen[fingerprint] for fingerprint in fingerprints]) for key, fingerprints in keys.items()
    }


async def queue_upload(project_key: str, version_key: str) -> int:
    cutoff = datetime.datetime.now(datetime.UTC) - TASK_LIFETIME
    async with db.session() as data:
        await data.begin_immediate()
        queued = await data.task(
            project_key=project_key,
            version_key=version_key,
            task_type=sql.TaskType.KEYSERVER_UPLOAD,
            status=sql.TaskStatus.QUEUED,
        ).all()
        reusable = [task for task in queued if task.added > cutoff]
        if reusable:
            await data.commit()
            return reusable[0].id
        task = _upload_task(project_key, version_key, None)
        data.add(task)
        await data.commit()
        return task.id


async def queue_upload_after_publication(data: db.Session, publish_task_id: int, task_args: dict[str, Any]) -> None:
    identity = args.SvnPublish.model_validate(task_args)
    if not await enabled(data, str(identity.project_key)):
        return
    data.add(_upload_task(str(identity.project_key), str(identity.version_key), publish_task_id))


async def record_get(data: db.Session, fingerprint: str) -> Record | None:
    value = await data.ns_text_get(_RECORD_NAMESPACE, fingerprint)
    if value is None:
        return None
    stored = json.loads(value)
    return Record(stored["digest"], stored["reply"], datetime.datetime.fromisoformat(stored["accepted"]))


async def record_set(data: db.Session, fingerprint: str, digest: str, reply: Reply) -> None:
    accepted = datetime.datetime.now(datetime.UTC).isoformat()
    value = json.dumps({"digest": digest, "reply": reply.value, "accepted": accepted})
    await data.ns_text_set(_RECORD_NAMESPACE, fingerprint, value)


async def scan(data: db.Session, committee_key: str, bundles: list[pathlib.Path]) -> Scan:
    found = Scan()
    signed: list[Signed] = []
    for bundle in bundles:
        signatures, skipped, problem = await asyncio.to_thread(_read_bundle, bundle)
        signed.extend(signatures)
        found.skipped += skipped
        if problem is not None:
            found.problems.append(f"{bundle.name}: {problem}")
    found.signatures = len(signed)
    if not signed:
        return found
    candidates = await _committee_keys(data, committee_key, {signature.issuer for signature in signed})
    for signature in signed:
        _attribute(found, candidates, signature)
    return found


async def selected_bundles(directory: pathlib.Path, release: sql.Release) -> list[pathlib.Path]:
    policy = release.project.release_policy
    patterns = (policy.file_tag_mappings or {}).get(_TAG) if (policy is not None) else None
    if (not patterns) or (".." in "".join(patterns)):
        return []
    return await asyncio.to_thread(_selected_bundles, directory, list(patterns))


def session() -> aiohttp.ClientSession:
    return util.create_secure_session(timeout=_TIMEOUT)


async def upload(session: aiohttp.ClientSession, certificate: sql.SigningCertificate) -> Reply:
    try:
        keytext = pgp.certificate_rearmored(_armor(certificate))
    except ValueError:
        return Reply.INVALID
    try:
        async with session.post(
            f"https://{HOST}/pks/add", data={"keytext": keytext, "options": "mr"}, allow_redirects=False
        ) as response:
            if response.status in _TRANSIENT_STATUSES:
                return Reply.UNKNOWN
            if 400 <= response.status < 500:
                return Reply.INVALID
            if response.status != 200:
                return Reply.UNKNOWN
            body = await _read_bounded(response.content, _MAX_REPLY_BYTES)
    except aiohttp.ClientError, TimeoutError:
        return Reply.UNKNOWN
    return Reply.UNKNOWN if (body is None) else _reply(body)


async def verify(signer: Signer) -> bool:
    try:
        key = pgp.certificate_for_fingerprint(_armor(signer.certificate), signer.certificate.fingerprint)
    except ValueError, openpgp.errors.Error:
        return False
    if key is None:
        return False
    limit = config.get().MAX_EXTRACT_SIZE
    for signed in signer.signatures[:VERIFY_ATTEMPTS]:
        if await asyncio.to_thread(_verify_signed, signed, key, paths.get_tmp_dir().path, limit):
            return True
    return False


def _armor(certificate: sql.SigningCertificate) -> str:
    armored: str | bytes = certificate.ascii_armored_key
    if isinstance(armored, bytes):
        return armored.decode("utf-8", errors="replace")
    return armored


def _attribute(found: Scan, candidates: list[tuple[sql.SigningCertificate, str, str]], signed: Signed) -> None:
    matches = {
        (certificate.fingerprint, fingerprint): certificate
        for certificate, fingerprint, key_id in candidates
        if signed.issuer in (fingerprint, key_id)
    }
    if not matches:
        found.unlinked.add(signed.issuer)
        return
    if len(matches) > 1:
        found.ambiguous.add(signed.issuer)
        return
    (primary, fingerprint), certificate = next(iter(matches.items()))
    signer = found.signers.setdefault(primary, Signer(certificate))
    signer.fingerprints.add(fingerprint)
    signer.signatures.append(signed)


def _bundle_signatures(path: pathlib.Path, archive: zipfile.ZipFile) -> tuple[list[Signed], int]:
    signatures: list[Signed] = []
    skipped = 0
    attempted = 0
    total = 0
    for member in archive.infolist():
        if not member.filename.endswith(".asc"):
            continue
        attempted += 1
        if _signature_unreadable(member, attempted, total):
            skipped += 1
            continue
        armored = _read_member(archive, member, _MAX_SIGNATURE_BYTES)
        total += member.file_size
        issuer = None if (armored is None) else _issuer(armored)
        if issuer is None:
            skipped += 1
            continue
        signatures.append(Signed(path, member.filename, issuer))
    return signatures, skipped


def _central_directory_problem(path: pathlib.Path) -> str | None:
    size = path.stat().st_size
    with path.open("rb") as stream:
        start = max(0, size - _END_RECORD_SEARCH_BYTES)
        stream.seek(start)
        tail = stream.read()
    offset = tail.rfind(_END_RECORD)
    if (offset < 0) or ((len(tail) - offset) < _END_RECORD_BYTES):
        return "this is not a ZIP file"
    locator = offset - _ZIP64_LOCATOR_BYTES
    if (locator >= 0) and (tail[locator : locator + 4] == _ZIP64_LOCATOR):
        return "this is a ZIP64 file, which ATR doesn't read"
    (directory_bytes,) = struct.unpack("<I", tail[offset + 12 : offset + 16])
    if directory_bytes > _MAX_CENTRAL_DIRECTORY_BYTES:
        return "this ZIP file has too many entries"
    return None


async def _committee_keys(
    data: db.Session, committee_key: str, issuers: set[str]
) -> list[tuple[sql.SigningCertificate, str, str]]:
    via = sql.validate_instrumented_attribute
    statement = (
        sqlmodel.select(sql.SigningCertificate, via(sql.SigningKey.fingerprint), via(sql.SigningKey.key_id))
        .join(sql.SigningKey, via(sql.SigningKey.certificate_fingerprint) == via(sql.SigningCertificate.fingerprint))
        .join(sql.KeyLink, via(sql.KeyLink.key_fingerprint) == via(sql.SigningCertificate.fingerprint))
        .where(
            via(sql.KeyLink.committee_key) == committee_key,
            via(sql.KeyLink.svn_removed_flagged).is_(None),
            via(sql.SigningCertificate.deleted).is_(None),
            sqlalchemy.or_(
                via(sql.SigningKey.fingerprint).in_(sorted(issuers)),
                via(sql.SigningKey.key_id).in_(sorted(issuers)),
            ),
        )
    )
    rows = (await data.execute(statement)).all()
    return [(certificate, fingerprint, key_id) for certificate, fingerprint, key_id in rows]


def _copy_bounded(source: IO[bytes], sink: IO[bytes], limit: int) -> None:
    written = 0
    while chunk := source.read(_CHUNK_BYTES):
        written += len(chunk)
        if written > limit:
            raise ValueError("The signed file is too large to verify")
        sink.write(chunk)


def _fingerprint_visibility(found: list[bool | None]) -> Visibility:
    if (len(found) == _LOOKUP_ATTEMPTS) and all(answer is True for answer in found):
        return Visibility.VISIBLE
    if (len(found) == _LOOKUP_ATTEMPTS) and all(answer is False for answer in found):
        return Visibility.MISSING
    return Visibility.UNCERTAIN


def _issuer(armored: bytes) -> str | None:
    try:
        detached, _ = openpgp.composed.DetachedSignature.from_armor(armored.decode("utf-8"))
    except UnicodeDecodeError, openpgp.errors.Error:
        return None
    signature = detached.signature
    issuers = [*signature.issuer_fingerprint(), *signature.issuer_key_id()]
    return issuers[0].lower() if issuers else None


def _key_visibility(seen: list[Visibility]) -> Visibility:
    if Visibility.UNCERTAIN in seen:
        return Visibility.UNCERTAIN
    if Visibility.MISSING in seen:
        return Visibility.MISSING
    return Visibility.VISIBLE


async def _lookup_once(session: aiohttp.ClientSession, fingerprint: str) -> bool | None:
    params = {"op": "get", "options": "mr", "search": f"0x{fingerprint}"}
    try:
        async with session.get(f"https://{HOST}/pks/lookup", params=params, allow_redirects=False) as response:
            if response.status == 404:
                return False
            if response.status != 200:
                return None
            try:
                prefix = await response.content.readexactly(_LOOKUP_PREFIX_BYTES)
            except asyncio.IncompleteReadError as e:
                prefix = e.partial
    except aiohttp.ClientError, TimeoutError:
        return None
    return True if (_ARMOR_HEADER in prefix) else None


def _read_bundle(path: pathlib.Path) -> tuple[list[Signed], int, str | None]:
    try:
        problem = _central_directory_problem(path)
        if problem is not None:
            return [], 0, problem
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if len(set(names)) != len(names):
                return [], 0, "this ZIP file has more than one entry with the same name"
            signatures, skipped = _bundle_signatures(path, archive)
    except _ZIP_ERRORS as e:
        return [], 0, f"ATR could not read this file: {e}"
    return signatures, skipped, None


async def _read_bounded(stream: aiohttp.StreamReader, limit: int) -> bytes | None:
    body = b""
    while chunk := await stream.read(limit + 1 - len(body)):
        body += chunk
        if len(body) > limit:
            return None
    return body


def _read_member(archive: zipfile.ZipFile, member: zipfile.ZipInfo, limit: int) -> bytes | None:
    with archive.open(member) as source:
        content = source.read(limit + 1)
    return None if (len(content) > limit) else content


def _reply(body: bytes) -> Reply:
    try:
        outcome = json.loads(body)
    except ValueError:
        return Reply.UNKNOWN
    if not isinstance(outcome, dict):
        return Reply.UNKNOWN
    for reply in (Reply.INVALID, Reply.INSERTED, Reply.UPDATED, Reply.IGNORED):
        if outcome.get(reply.value):
            return reply
    return Reply.UNKNOWN


def _selected_bundles(directory: pathlib.Path, patterns: list[str]) -> list[pathlib.Path]:
    bundles: list[pathlib.Path] = []
    for match in paths.tag_matches(directory, patterns):
        path = pathlib.Path(match)
        if match.endswith("/") and path.is_dir():
            bundles.extend(sorted(child for child in path.iterdir() if (child.suffix == ".ntb") and child.is_file()))
        elif (path.suffix == ".ntb") and path.is_file():
            bundles.append(path)
    return bundles


def _signature_unreadable(member: zipfile.ZipInfo, attempted: int, total: int) -> bool:
    if attempted > _MAX_SIGNATURE_MEMBERS:
        return True
    if member.flag_bits & 0x1:
        return True
    return (member.file_size > _MAX_SIGNATURE_BYTES) or ((total + member.file_size) > _MAX_SIGNATURE_TOTAL_BYTES)


def _upload_task(project_key: str, version_key: str, publish_task_id: int | None) -> sql.Task:
    task_args = args.KeyserverUpload(
        project_key=safe.ProjectKey(project_key),
        version_key=safe.VersionKey(version_key),
        publish_task_id=publish_task_id,
    ).model_dump()
    return sql.Task(
        status=sql.TaskStatus.QUEUED,
        task_type=sql.TaskType.KEYSERVER_UPLOAD,
        task_args=task_args,
        asf_uid=constants.SYSTEM_SERVICE_UID,
        project_key=project_key,
        version_key=version_key,
        revision_number=None,
        primary_rel_path=None,
    )


def _verify_signed(signed: Signed, key: openpgp.composed.SignedPublicKey, directory: pathlib.Path, limit: int) -> bool:
    target = directory / f"keyserver-{uuid.uuid4().hex}"
    try:
        with zipfile.ZipFile(signed.bundle) as archive:
            armored = _read_member(archive, archive.getinfo(signed.member), _MAX_SIGNATURE_BYTES)
            member = archive.getinfo(signed.member.removesuffix(".asc"))
            if (armored is None) or (member.flag_bits & 0x1) or (member.file_size > limit):
                return False
            with archive.open(member) as source, target.open("xb") as sink:
                _copy_bounded(source, sink, limit)
        detached, _ = openpgp.composed.DetachedSignature.from_armor(armored.decode("utf-8"))
        detached.verify_file(key, str(target))
    except (KeyError, UnicodeDecodeError, openpgp.errors.Error, *_ZIP_ERRORS):
        return False
    finally:
        target.unlink(missing_ok=True)
    return True
