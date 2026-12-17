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

import contextlib
import datetime
import unittest.mock as mock
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Final

import pytest
import sqlalchemy
import sqlalchemy.event
import sqlalchemy.ext.asyncio
import sqlalchemy.pool
import sqlmodel

import atr.db as db
import atr.models.args as args
import atr.models.results as results
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage.writers.checks as checks_writer
import atr.storage.writers.release as release
import atr.tasks.checks.dist as dist
import atr.tasks.task as task

_SHA512: Final[str] = "ab" * 64
_SHA256: Final[str] = "cd" * 32
_SHA1: Final[str] = "ef" * 20
_MD5: Final[str] = "01" * 16
_NAME: Final[str] = "apache-one-1.0.0.tar.gz"
_FINGERPRINT: Final[str] = "0123456789abcdef0123456789abcdef01234567"


class _FakeResponse:
    def __init__(self, chunks: list[bytes]) -> None:
        self.status = 200
        self.content = self
        self.__chunks = chunks

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def iter_chunked(self, _size: int):
        for chunk in self.__chunks:
            yield chunk


class _FakeSession:
    def __init__(self, chunks: list[bytes]) -> None:
        self.__chunks = chunks

    def get(self, _url: str, **_kwargs: object) -> _FakeResponse:
        return _FakeResponse(self.__chunks)


@pytest.fixture
async def sessionmaker() -> AsyncIterator[sqlalchemy.ext.asyncio.async_sessionmaker[db.Session]]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )

    @sqlalchemy.event.listens_for(engine.sync_engine, "connect")
    def _fk_on(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(sqlmodel.SQLModel.metadata.create_all)
    maker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    yield maker
    await engine.dispose()


@pytest.mark.parametrize(
    ("path", "text", "expected"),
    [
        (f"{_NAME}.sha512", f"{_SHA512}  {_NAME}\n", ("sha512", _SHA512)),
        (f"{_NAME}.sha256", f"SHA256 ({_NAME}) = {_SHA256}\n", ("sha256", _SHA256)),
        (f"{_NAME}.sha1", f"{_NAME}: {' '.join(_SHA1.upper()[i : i + 4] for i in range(0, 40, 4))}\n", ("sha1", _SHA1)),
        (f"{_NAME}.md5", f"MD5 ({_NAME}) = {_MD5}\n", ("md5", _MD5)),
        # A .sha file doesn't say which algorithm, so the length of the value does
        (f"{_NAME}.sha", f"{_SHA1}\n", ("sha1", _SHA1)),
        (f"{_NAME}.sha", f"{_SHA512}\n", ("sha512", _SHA512)),
        # A listing of the whole release gives the artifact's own line, wherever it comes
        (f"{_NAME}.sha512", f"{'00' * 64}  other.zip\n{_SHA512} *dist/{_NAME}\n", ("sha512", _SHA512)),
        (f"{_NAME}.sha256", f"SHA256 (other.zip) = {'00' * 32}\nSHA256 ({_NAME}) = {_SHA256}\n", ("sha256", _SHA256)),
        (f"{_NAME}.sha512", f"{_SHA512}  {_NAME}\r\n", ("sha512", _SHA512)),
        (
            f"{_NAME}.sha1",
            f"{_NAME}: {' '.join(_SHA1.upper()[i : i + 4] for i in range(0, 40, 4))}\r\n",
            ("sha1", _SHA1),
        ),
    ],
)
def test_checksum_files_give_their_algorithm_and_value(path: str, text: str, expected: tuple[str, str]) -> None:
    assert dist._expected(path, text, _NAME) == expected


def test_a_multi_digest_file_gives_its_strongest_value() -> None:
    sha512_lines = "\n".join(
        "              " + " ".join(_SHA512.upper()[j : j + 8] for j in range(i, i + 32, 8)) for i in range(0, 128, 32)
    )
    text = (
        f"{_NAME}:    MD5 = {' '.join(_MD5.upper()[i : i + 2] for i in range(0, 32, 2))}\n"
        f"{_NAME}:   SHA1 = {' '.join(_SHA1.upper()[i : i + 4] for i in range(0, 40, 4))}\n"
        f"{_NAME}: SHA512 =\n{sha512_lines}\n"
        f"{_NAME}: RMD160 = 0000 0000\n"
    )
    assert dist._expected(f"{_NAME}.mds", text, _NAME) == ("sha512", _SHA512)


@pytest.mark.parametrize(
    ("path", "text"),
    [
        (f"{_NAME}.sha512", ""),
        (f"{_NAME}.sha512", "not a checksum\n"),
        # The value doesn't fit the algorithm the suffix names
        (f"{_NAME}.sha512", f"{_SHA256}  {_NAME}\n"),
        (f"{_NAME}.sha", "abc123\n"),
        # A listing that leaves the artifact out
        (f"{_NAME}.sha512", f"{'00' * 64}  one.zip\n{'11' * 64}  two.zip\n"),
    ],
)
def test_malformed_checksum_files_give_nothing(path: str, text: str) -> None:
    assert dist._expected(path, text, _NAME) is None


@pytest.mark.parametrize(
    ("expected", "digests", "status", "message"),
    [
        (("sha512", _SHA512), {"sha512": _SHA512}, sql.CheckResultStatus.NOTE, "Hash (sha512) matches"),
        (("sha512", _SHA512), {"sha512": "00" * 64}, sql.CheckResultStatus.BLOCKER, "Hash (sha512) mismatch"),
        (("md5", _MD5), {"md5": _MD5}, sql.CheckResultStatus.CONCERN, "Hash (md5) matches, but md5"),
        (None, {}, sql.CheckResultStatus.BLOCKER, "Malformed checksum file"),
    ],
)
def test_hash_findings(
    expected: tuple[str, str] | None, digests: dict[str, str], status: sql.CheckResultStatus, message: str
) -> None:
    found = dist._hash_result(
        _artifact_row(), f"{_NAME}.sha512", "contents", expected, {**digests, "sha3_256": "aa" * 32}
    )
    assert (found.checker, found.status) == (dist.HASHING_CHECKER, status)
    assert found.message.startswith(message)
    assert found.data["artifact_sha3_256"] == "aa" * 32


def test_an_artifact_without_a_checksum_is_a_blocker() -> None:
    found = dist._hash_result(_artifact_row(), None, None, None, {"sha3_256": "aa" * 32})
    assert (found.status, found.message) == (sql.CheckResultStatus.BLOCKER, "No checksum file")


@pytest.mark.asyncio
async def test_a_signer_other_than_the_committer_is_a_concern(monkeypatch, tmp_path) -> None:
    signature_file = tmp_path / "artifact.asc"
    signature_file.write_text("signature")
    verified = {"verified": True, "fingerprint": _FINGERPRINT, "signer_is_uploader": False}
    monkeypatch.setattr(dist.signature, "verify", mock.AsyncMock(return_value=verified))

    found, fingerprint = await dist._signature(
        "alpha", _artifact_row(svn_committer="alice"), f"{_NAME}.asc", tmp_path, signature_file, None
    )

    assert [(result.checker, result.status) for result in found] == [
        (dist.SIGNATURE_CHECKER, sql.CheckResultStatus.NOTE),
        (dist.COMMITTER_CHECKER, sql.CheckResultStatus.CONCERN),
    ]
    assert found[1].data["committer"] == "alice"
    assert fingerprint == _FINGERPRINT


@pytest.mark.asyncio
async def test_no_committer_means_no_comparison_with_the_signer(monkeypatch, tmp_path) -> None:
    signature_file = tmp_path / "artifact.asc"
    signature_file.write_text("signature")
    verified = {"verified": True, "fingerprint": _FINGERPRINT, "signer_is_uploader": False}
    monkeypatch.setattr(dist.signature, "verify", mock.AsyncMock(return_value=verified))

    found, _fingerprint = await dist._signature(
        "alpha", _artifact_row(), f"{_NAME}.asc", tmp_path, signature_file, None
    )

    assert [result.checker for result in found] == [dist.SIGNATURE_CHECKER]


@pytest.mark.asyncio
async def test_a_bad_signature_is_a_blocker_and_names_no_signer(monkeypatch, tmp_path) -> None:
    signature_file = tmp_path / "artifact.asc"
    signature_file.write_text("signature")
    refused = {"verified": False, "error": "No valid signature found"}
    monkeypatch.setattr(dist.signature, "verify", mock.AsyncMock(return_value=refused))

    found, fingerprint = await dist._signature(
        "alpha", _artifact_row(svn_committer="alice"), f"{_NAME}.asc", tmp_path, signature_file, None
    )

    assert [(result.status, result.message) for result in found] == [
        (sql.CheckResultStatus.BLOCKER, "No valid signature found")
    ]
    assert fingerprint is None


@pytest.mark.asyncio
async def test_a_signature_from_a_key_atr_does_not_have_is_a_concern(monkeypatch, tmp_path) -> None:
    signature_file = tmp_path / "artifact.asc"
    signature_file.write_text("signature")
    unknown = {"verified": False, "error": "Unknown signing key", "error_kind": "unknown_key"}
    monkeypatch.setattr(dist.signature, "verify", mock.AsyncMock(return_value=unknown))

    found, fingerprint = await dist._signature(
        "alpha", _artifact_row(svn_committer="alice"), f"{_NAME}.asc", tmp_path, signature_file, None
    )

    assert [(result.status, result.message) for result in found] == [
        (sql.CheckResultStatus.CONCERN, "Unknown signing key")
    ]
    assert fingerprint is None


@pytest.mark.asyncio
async def test_a_file_not_yet_on_the_download_servers_defers_the_check_before_any_download(
    monkeypatch, sessionmaker
) -> None:
    task_id = await _seed_release_and_task(sessionmaker, results.DistCheck(attempts=3))
    recorded, downloaded = _patch_check(monkeypatch, sessionmaker, present=set())

    with pytest.raises(task.DeferredError) as raised:
        await dist.check(_task_args().model_dump(), task_id=task_id)

    assert raised.value.seconds == dist._RETRY_SECONDS
    assert isinstance(raised.value.result, results.DistCheck)
    assert raised.value.result.attempts == 4
    assert (recorded, downloaded) == ([], [])


@pytest.mark.asyncio
async def test_the_last_attempt_records_what_it_could_not_fetch(monkeypatch, sessionmaker) -> None:
    task_id = await _seed_release_and_task(sessionmaker, results.DistCheck(attempts=dist._ATTEMPTS - 1))
    recorded, downloaded = _patch_check(monkeypatch, sessionmaker, present=set())

    await dist.check(_task_args().model_dump(), task_id=task_id)

    ((found, facts),) = recorded
    assert [(result.checker, result.status, result.primary_rel_path) for result in found] == [
        (dist.FETCH_CHECKER, sql.CheckResultStatus.EXCEPTION, _NAME)
    ]
    assert (facts, downloaded) == ([], [])


@pytest.mark.asyncio
async def test_a_release_that_has_left_dist_is_not_checked(monkeypatch, sessionmaker) -> None:
    task_id = await _seed_release_and_task(sessionmaker, results.DistCheck(), archived=True)
    recorded, downloaded = _patch_check(monkeypatch, sessionmaker, present={_NAME})

    outcome = await dist.check(_task_args().model_dump(), task_id=task_id)

    assert outcome.message.startswith("The release has left dist")
    assert (recorded, downloaded) == ([], [])


@pytest.mark.asyncio
async def test_a_checksum_and_signature_the_catalogue_missed_are_found_beside_the_artifact(monkeypatch) -> None:
    present = {_NAME, f"{_NAME}.sha256", f"{_NAME}.md5", f"{_NAME}.mds", f"{_NAME}.sig"}
    monkeypatch.setattr(dist, "_exists", _exists_for(present))

    plan = await dist._plan(mock.MagicMock(), _artifact_row())

    # Taken in the order the catalogue pairs them, so a weaker file never shadows a stronger one
    assert (plan.checksum_path, plan.signature_path) == (f"{_NAME}.sha256", f"{_NAME}.sig")


@pytest.mark.asyncio
async def test_a_signature_not_yet_beside_its_artifact_defers_the_check(monkeypatch, sessionmaker) -> None:
    task_id = await _seed_release_and_task(sessionmaker, results.DistCheck(attempts=3))
    recorded, downloaded = _patch_check(monkeypatch, sessionmaker, present={_NAME, f"{_NAME}.sha512"})

    with pytest.raises(task.DeferredError) as raised:
        await dist.check(_task_args().model_dump(), task_id=task_id)

    assert isinstance(raised.value.result, results.DistCheck)
    assert "no signature beside it" in raised.value.result.message
    assert (recorded, downloaded) == ([], [])


@pytest.mark.asyncio
async def test_the_last_attempt_checks_an_artifact_whose_signature_never_came(monkeypatch, sessionmaker) -> None:
    task_id = await _seed_release_and_task(sessionmaker, results.DistCheck(attempts=dist._ATTEMPTS - 1))
    recorded, downloaded = _patch_check(monkeypatch, sessionmaker, present={_NAME, f"{_NAME}.sha512"})

    await dist.check(_task_args().model_dump(), task_id=task_id)

    assert (len(recorded), downloaded) == (1, [_NAME])


@pytest.mark.parametrize(("status", "exists"), [(200, True), (302, False), (404, False)])
@pytest.mark.asyncio
async def test_a_file_sent_on_to_the_archive_is_not_on_the_download_servers(status: int, exists: bool) -> None:
    session = mock.MagicMock()
    session.head.return_value.__aenter__.return_value = mock.MagicMock(status=status)

    assert await dist._exists(session, f"https://downloads.apache.org/alpha/{_NAME}.sha512") is exists
    assert session.head.call_args.kwargs == {"allow_redirects": False}


@pytest.mark.asyncio
async def test_a_checksum_arriving_in_pieces_is_read_whole() -> None:
    text = f"{_SHA512}  {_NAME}\n"
    session = _FakeSession([text[:50].encode(), text[50:].encode()])

    assert await dist._fetch_text(session, "https://downloads.apache.org/x.sha512") == text


@pytest.mark.asyncio
async def test_recording_replaces_earlier_results_and_records_the_signer(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _seed_catalogued(data)
        await _seed_signing_key(data)
        writer = _checks_writer(data)
        first = _finding(sql.CheckResultStatus.BLOCKER, "Hash (sha512) mismatch")
        await writer.dist_record(safe.ProjectKey("alpha-one"), safe.VersionKey("1.0.0"), "1", [first], [])
        second = _finding(sql.CheckResultStatus.NOTE, "Hash (sha512) matches")
        signed = _facts(_FINGERPRINT, "bb" * 32)
        checked = datetime.datetime(2026, 12, 16, 9, 0, tzinfo=datetime.UTC)
        await writer.dist_record(
            safe.ProjectKey("alpha-one"), safe.VersionKey("1.0.0"), "1", [second], [signed], checked=checked
        )
        data.expire_all()

        rows = (await data.execute(sqlmodel.select(sql.CheckResult))).scalars().all()
        assert [(row.revision_number, row.message) for row in rows] == [(None, "Hash (sha512) matches")]
        # Brought in from a check made elsewhere, so dated when that ran
        assert rows[0].created == checked
        # The static catalogue is rebuilt to show them
        assert await data.task(task_type=sql.TaskType.CATALOG_SITE_GENERATE).all()
        artifact = await data.artifact(release_key="alpha-one-1.0.0", _unannounced=True).demand(RuntimeError())
        assert (artifact.key_fingerprint, artifact.signature_sha3_256) == (_FINGERPRINT, "bb" * 32)

        stored = (_FINGERPRINT, "bb" * 32, f"{_NAME}.asc", f"{_NAME}.sha512")
        # A later check that finds something else replaces nothing, and one that finds less clears nothing
        differing = checks_writer.DistArtifactFacts(_NAME, f"{_NAME}.asc", f"{_NAME}.sha256", None, "cc" * 32)
        unverified = checks_writer.DistArtifactFacts(_NAME, None, None, None, None)
        for facts in [differing, unverified]:
            await writer.dist_record(safe.ProjectKey("alpha-one"), safe.VersionKey("1.0.0"), "1", [], [facts])
            data.expire_all()
            artifact = await data.artifact(release_key="alpha-one-1.0.0", _unannounced=True).demand(RuntimeError())
            row = (
                artifact.key_fingerprint,
                artifact.signature_sha3_256,
                artifact.signature_path,
                artifact.checksum_path,
            )
            assert row == stored


@pytest.mark.asyncio
async def test_a_signature_other_than_the_one_the_row_names_adds_no_hash_or_key(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _seed_catalogued(data)
        await _seed_signing_key(data)
        # The row names the .asc, but the check read a .sig beside it
        read_sig = checks_writer.DistArtifactFacts(_NAME, f"{_NAME}.sig", f"{_NAME}.sha512", _FINGERPRINT, "bb" * 32)
        await _checks_writer(data).dist_record(
            safe.ProjectKey("alpha-one"), safe.VersionKey("1.0.0"), "1", [], [read_sig]
        )
        data.expire_all()

        artifact = await data.artifact(release_key="alpha-one-1.0.0", _unannounced=True).demand(RuntimeError())
        row = (artifact.signature_path, artifact.signature_sha3_256, artifact.key_fingerprint)
        assert row == (f"{_NAME}.asc", None, None)


@pytest.mark.asyncio
async def test_a_signer_atr_does_not_model_is_not_recorded_as_the_key(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _seed_catalogued(data)
        await _checks_writer(data).dist_record(
            safe.ProjectKey("alpha-one"), safe.VersionKey("1.0.0"), "1", [], [_facts(_FINGERPRINT, "bb" * 32)]
        )
        data.expire_all()

        artifact = await data.artifact(release_key="alpha-one-1.0.0", _unannounced=True).demand(RuntimeError())
        assert (artifact.key_fingerprint, artifact.signature_sha3_256) == (None, "bb" * 32)


@pytest.mark.asyncio
async def test_a_release_is_queued_for_checking_once_while_it_waits(sessionmaker) -> None:
    async with sessionmaker() as data:
        await _seed_catalogued(data)
        writer = _checks_writer(data)
        await writer.dist_queue(safe.ProjectKey("alpha-one"), safe.VersionKey("1.0.0"))
        await writer.dist_queue(safe.ProjectKey("alpha-one"), safe.VersionKey("1.0.0"))

        queued = await data.task(task_type=sql.TaskType.DIST_CHECK).all()
        assert [(row.project_key, row.version_key, row.task_args) for row in queued] == [
            ("alpha-one", "1.0.0", {"project_key": "alpha-one", "version_key": "1.0.0"})
        ]


@pytest.mark.asyncio
async def test_queueing_copes_with_two_checks_already_waiting(sessionmaker) -> None:
    # One that was running when the other was queued goes back to waiting if it defers
    async with sessionmaker() as data:
        await _seed_catalogued(data)
        for _ in range(2):
            data.add(
                sql.Task(
                    task_type=sql.TaskType.DIST_CHECK,
                    task_args=_task_args().model_dump(),
                    asf_uid="system",
                    project_key="alpha-one",
                    version_key="1.0.0",
                )
            )
        await data.commit()

        await _checks_writer(data).dist_queue(safe.ProjectKey("alpha-one"), safe.VersionKey("1.0.0"))

        assert len(await data.task(task_type=sql.TaskType.DIST_CHECK).all()) == 2


def _artifact_row(svn_committer: str | None = None) -> sql.Artifact:
    return sql.Artifact(
        project_key="alpha-one",
        version="1.0.0",
        artifact_path=_NAME,
        download_path_suffix="alpha/one/1.0.0",
        svn_committer=svn_committer,
    )


def _checks_writer(data: db.Session) -> checks_writer.FoundationAdmin:
    writer = object.__new__(checks_writer.FoundationAdmin)
    writer._FoundationAdmin__data = data
    writer._FoundationAdmin__asf_uid = "tester"
    writer._FoundationAdmin__write_as = mock.MagicMock()
    return writer


def _exists_for(present: set[str]):
    async def exists(_session, url: str) -> bool:
        return url.rsplit("/", 1)[-1] in present

    return exists


def _facts(fingerprint: str | None, signature_sha3: str) -> checks_writer.DistArtifactFacts:
    return checks_writer.DistArtifactFacts(_NAME, f"{_NAME}.asc", f"{_NAME}.sha512", fingerprint, signature_sha3)


def _finding(status: sql.CheckResultStatus, message: str) -> checks_writer.DistResult:
    return checks_writer.DistResult(dist.HASHING_CHECKER, _NAME, status, message, {})


def _patch_check(monkeypatch, maker, present: set[str]) -> tuple[list[tuple[list, list]], list[str]]:
    # The check against a database, with the download servers holding only the files named in
    # present. Returns what it records and which artifacts it downloaded
    recorded: list[tuple[list, list]] = []
    downloaded: list[str] = []

    async def record(_project_key, _version_key, _checker_version, found, facts) -> None:
        recorded.append((list(found), list(facts)))

    async def artifact(_session, _committee_key, plan, _expiry_at):
        downloaded.append(plan.artifact.artifact_path)
        return [], None

    @contextlib.asynccontextmanager
    async def write_as_system(_service) -> AsyncGenerator[mock.MagicMock]:
        yield mock.MagicMock(checks_dist_record=record)

    @contextlib.asynccontextmanager
    async def http_session(**_kwargs) -> AsyncGenerator[mock.MagicMock]:
        yield mock.MagicMock()

    monkeypatch.setattr(dist.db, "session", maker)
    monkeypatch.setattr(dist.storage, "write_as_system", write_as_system)
    monkeypatch.setattr(dist.util, "create_secure_session", http_session)
    monkeypatch.setattr(dist, "_exists", _exists_for(present))
    monkeypatch.setattr(dist, "_artifact", artifact)
    return recorded, downloaded


async def _seed_catalogued(data: db.Session) -> None:
    data.add(sql.Committee(key="alpha", name="Alpha", is_podling=False))
    data.add(sql.Project(key="alpha-one", name="Apache Alpha One", committee_key="alpha"))
    await data.commit()
    writer = object.__new__(release.FoundationAdmin)
    writer._FoundationAdmin__data = data
    writer._FoundationAdmin__asf_uid = "tester"
    writer._FoundationAdmin__write_as = mock.MagicMock()
    artifact = release.ArtifactInput(
        artifact_path=_NAME,
        classification="source",
        download_path_suffix="alpha/one/1.0.0",
        signature_path=f"{_NAME}.asc",
        checksum_path=f"{_NAME}.sha512",
    )
    released = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
    error = await writer.catalogue_release(safe.ProjectKey("alpha-one"), safe.VersionKey("1.0.0"), released, [artifact])
    assert error is None


async def _seed_release_and_task(maker, progress: results.DistCheck, archived: bool = False) -> int:
    async with maker() as data:
        await _seed_catalogued(data)
        if archived:
            release = await data.release(key="alpha-one-1.0.0", _project=False, _committee=False).demand(RuntimeError())
            release.is_archived = True
            data.add(release)
        row = sql.Task(
            task_type=sql.TaskType.DIST_CHECK,
            task_args=_task_args().model_dump(),
            asf_uid="system",
            result=progress,
        )
        data.add(row)
        await data.commit()
        return row.id


async def _seed_signing_key(data: db.Session) -> None:
    data.add(sql.SigningCertificate(fingerprint=_FINGERPRINT, apache_uid="alice", ascii_armored_key="key"))
    data.add(
        sql.SigningKey(
            fingerprint=_FINGERPRINT,
            certificate_fingerprint=_FINGERPRINT,
            is_primary=True,
            key_id=_FINGERPRINT[-16:],
            algorithm=1,
            length=4096,
            created=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        )
    )
    await data.commit()


def _task_args() -> args.DistCheck:
    return args.DistCheck(project_key=safe.ProjectKey("alpha-one"), version_key=safe.VersionKey("1.0.0"))
