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
import functools
import inspect
import json
import os
import pathlib
import struct
import unittest.mock as mock
import zipfile
from collections.abc import AsyncIterator
from types import SimpleNamespace

import aiohttp
import pytest
import sqlalchemy
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.config as config
import atr.constants as constants
import atr.db as db
import atr.db.interaction as interaction
import atr.form as form
import atr.keyserver as keyserver
import atr.models.results as results
import atr.models.safe as safe
import atr.models.sql as sql
import atr.post.projects
import atr.shared.keyserver
import atr.shared.projects
import atr.storage as storage
import atr.storage.writers.project
import atr.tasks as tasks
import atr.tasks.checks as checks
import atr.tasks.checks.signers as signers
import atr.tasks.keyupload as keyupload
import atr.tasks.task as task
import atr.worker as worker
import tests.unit.pgp_fixtures as pgp_fixtures
import tests.unit.recorders as recorders

_ARMOR = b"-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nxjMEX...\n"
_ARTIFACT = "org/apache/example/1.0/example-1.0.jar"
_PRIMARY = pgp_fixtures.EXPIRED_SUBKEY_PRIMARY_FINGERPRINT
_SIGNING = pgp_fixtures.EXPIRED_SUBKEY_SIGNING_FINGERPRINT


class FakeStream:
    def __init__(self, body: bytes) -> None:
        self.body = body

    async def read(self, n: int) -> bytes:
        chunk, self.body = self.body[:n], self.body[n:]
        return chunk

    async def readexactly(self, n: int) -> bytes:
        if len(self.body) < n:
            partial, self.body = self.body, b""
            raise asyncio.IncompleteReadError(partial, n)
        return await self.read(n)


class FakeResponse:
    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status = status
        self.content = FakeStream(body)

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class FakeSession:
    def __init__(self, lookups: dict[str, list[int]] | None = None, post: FakeResponse | Exception | None = None):
        self.lookups = {fingerprint: list(statuses) for fingerprint, statuses in (lookups or {}).items()}
        self.post_reply = post
        self.posts: list[dict[str, str]] = []

    def get(self, url: str, params: dict[str, str], allow_redirects: bool) -> FakeResponse:
        statuses = self.lookups[params["search"].removeprefix("0x")]
        status = statuses.pop(0) if (len(statuses) > 1) else statuses[0]
        return FakeResponse(status, _ARMOR if (status == 200) else b"")

    def post(self, url: str, data: dict[str, str], allow_redirects: bool) -> FakeResponse:
        self.posts.append(data)
        if isinstance(self.post_reply, Exception):
            raise self.post_reply
        return self.post_reply or FakeResponse(200, b'{"inserted": ["x"]}')


@pytest.fixture
async def sqlite_sessionmaker(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[sqlalchemy.ext.asyncio.async_sessionmaker[db.Session]]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(sqlmodel.SQLModel.metadata.create_all)
    sessionmaker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    monkeypatch.setattr(db, "session", lambda log_queries=None: sessionmaker())
    yield sessionmaker
    await engine.dispose()


def test_central_directory_bound_skips_files_it_should_not_open(tmp_path: pathlib.Path) -> None:
    good = _bundle(tmp_path / "good.ntb", {_ARTIFACT: b"jar"})
    garbage = tmp_path / "garbage.ntb"
    garbage.write_bytes(b"not a zip")
    zip64 = tmp_path / "zip64.ntb"
    zip64.write_bytes(b"PK\x06\x07" + bytes(16) + b"PK\x05\x06" + struct.pack("<HHHHIIH", 0, 0, 1, 1, 46, 0, 0))
    commented = tmp_path / "commented.ntb"
    end = b"PK\x05\x06" + struct.pack("<HHHHIIH", 0, 0, 1, 1, 46, 0, 65535)
    commented.write_bytes(b"PK\x06\x07" + bytes(16) + end + b"x" * 65535)
    huge = tmp_path / "huge.ntb"
    huge.write_bytes(b"PK\x05\x06" + struct.pack("<HHHHIIH", 0, 0, 1, 1, 128 * 1024 * 1024, 0, 0))

    assert keyserver._central_directory_problem(good) is None
    assert "not a ZIP" in (keyserver._central_directory_problem(garbage) or "")
    assert "ZIP64" in (keyserver._central_directory_problem(zip64) or "")
    assert "ZIP64" in (keyserver._central_directory_problem(commented) or "")
    assert "too many" in (keyserver._central_directory_problem(huge) or "")


async def test_check_records_a_note_and_queues_an_upload_for_a_missing_key(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    (tmp_path / "maven").mkdir()
    _signed_bundle(tmp_path / "maven")
    async with sqlite_sessionmaker() as data:
        await _release_rows(data, sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        await _linked_key_rows(data)
        policy = sql.ReleasePolicy(file_tag_mappings={"maven": ["maven/"]})
        data.add(policy)
        await data.flush()
        project = await data.project(key="example").demand(RuntimeError("missing"))
        project.release_policy_id = policy.id
        await data.commit()
    monkeypatch.setattr(config, "is_dev_environment", lambda: False)
    monkeypatch.setattr(
        keyserver, "session", lambda: contextlib.nullcontext(FakeSession({_PRIMARY: [404], _SIGNING: [404]}))
    )
    queue = mock.AsyncMock(return_value=3)
    monkeypatch.setattr(keyserver, "queue_upload", queue)
    recorder = recorders.RecorderStub(safe.StatePath(tmp_path, tmp_path), "keyserver", signers.CHECK_VERSION)
    recorder.constructed = True
    recorder.abs_path_base = lambda: safe.StatePath(tmp_path, tmp_path)

    await signers.check(_check_arguments(recorder, "maven/example-1.0.ntb"))

    queue.assert_awaited_once_with("example", "1.0")
    assert [status for status, _, _ in recorder.messages] == ["note"]
    assert "was not on keyserver.ubuntu.com" in recorder.messages[0][1]


async def test_eligible_rechecks_the_setting_the_link_and_the_release(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "is_dev_environment", lambda: False)
    async with sqlite_sessionmaker() as data:
        await _release_rows(data, sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        await _linked_key_rows(data)
        certificate = _certificate()
        assert await keyserver.eligible(data, "example-1.0", "example", "example", certificate)
        assert not await keyserver.eligible(data, "example-2.0", "example", "example", certificate)
        changed = sql.SigningCertificate(
            fingerprint=_PRIMARY, ascii_armored_key=pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC
        )
        assert not await keyserver.eligible(data, "example-1.0", "example", "example", changed)
        link = await data.execute(sqlmodel.select(sql.KeyLink))
        link.scalar_one().svn_removed_flagged = datetime.datetime.now(datetime.UTC)
        await data.commit()
        assert not await keyserver.eligible(data, "example-1.0", "example", "example", certificate)


async def test_held_needs_publication_to_asf_distribution(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    release = sql.Release(project_key="example", version="1.0", phase=sql.ReleasePhase.RELEASE_PREVIEW, expedited=True)
    async with sqlite_sessionmaker() as data:
        monkeypatch.setattr(config, "svn_publish_kind", lambda: config.SvnPublishKind.LOCAL_REPOSITORY)
        assert await keyserver.held(data, release)
        monkeypatch.setattr(config, "svn_publish_kind", lambda: config.SvnPublishKind.ASF_DISTRIBUTION)
        assert await keyserver.held(data, release)
        data.add(
            sql.Task(
                task_type=sql.TaskType.SVN_PUBLISH,
                status=sql.TaskStatus.COMPLETED,
                asf_uid="alice",
                project_key="example",
                version_key="1.0",
                task_args={},
                started=datetime.datetime.now(datetime.UTC),
                completed=datetime.datetime.now(datetime.UTC),
                result=results.SvnPublish(kind="svn_publish", svn_revision=42, message="Published"),
            )
        )
        await data.commit()
        assert not await keyserver.held(data, release)
        assert not await keyserver.held(data, sql.Release(project_key="example", version="1.0", phase=release.phase))


async def test_enabled_needs_the_setting_and_a_deployed_host(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with sqlite_sessionmaker() as data:
        data.add(sql.ProjectSecurityOptions(project_key="on", keyserver_upload=True))
        data.add(sql.ProjectSecurityOptions(project_key="off"))
        await data.commit()
        monkeypatch.setattr(config, "is_dev_environment", lambda: False)
        assert await keyserver.enabled(data, "on")
        assert not await keyserver.enabled(data, "off")
        assert not await keyserver.enabled(data, "missing")
        monkeypatch.setattr(config, "is_dev_environment", lambda: True)
        assert not await keyserver.enabled(data, "on")


def test_expired_task_marks_unresolved_keys_as_failed() -> None:
    previous = results.KeyserverUpload(
        revision_number="00002",
        keys=[_key("a" * 40, "uploading"), _key("b" * 40, "visible")],
    )

    expired = keyupload._expired(previous)

    assert [key.state for key in expired.keys] == ["failed", "visible"]
    assert "an hour" in expired.keys[0].reason


async def test_lookup_round_needs_every_answer_to_agree() -> None:
    found, missing, mixed = "a" * 40, "b" * 40, "c" * 40
    session = FakeSession({found: [200], missing: [404], mixed: [200, 404]})

    seen = await keyserver.lookup_round(
        session,
        {
            "found": frozenset({found}),
            "missing": frozenset({missing}),
            "mixed": frozenset({mixed}),
            "subkey": frozenset({found, missing}),
        },
    )

    assert seen == {
        "found": keyserver.Visibility.VISIBLE,
        "missing": keyserver.Visibility.MISSING,
        "mixed": keyserver.Visibility.UNCERTAIN,
        "subkey": keyserver.Visibility.MISSING,
    }


async def test_ntb_checks_queue_a_fresh_check_each_time(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tasks.attestable, "write_checks_data", mock.AsyncMock())
    release = sql.Release(project_key="example", version="1.0", project=sql.Project(key="example", name="Example"))
    revision = safe.RevisionNumber("00001")
    async with sqlite_sessionmaker() as data:
        monkeypatch.setattr(keyserver, "enabled", mock.AsyncMock(return_value=False))
        assert await tasks.ntb_checks("alice", release, revision, "maven/a.ntb", data) == []
        monkeypatch.setattr(keyserver, "enabled", mock.AsyncMock(return_value=True))
        first, second = [(await tasks.ntb_checks("alice", release, revision, "maven/a.ntb", data))[0] for _ in range(2)]

    assert (first is not None) and (second is not None)
    assert first.task_type == sql.TaskType.KEYSERVER_CHECK
    assert first.revision_number == "00001"
    assert first.inputs_hash != second.inputs_hash


async def test_queue_upload_reuses_only_a_recent_queued_task(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session],
) -> None:
    async with sqlite_sessionmaker() as data:
        old = keyserver._upload_task("example", "1.0", None)
        old.added = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)
        active = keyserver._upload_task("example", "1.0", None)
        active.status = sql.TaskStatus.ACTIVE
        active.started = datetime.datetime.now(datetime.UTC)
        active.pid = os.getpid()
        data.add_all([old, active])
        await data.commit()

    first = await keyserver.queue_upload("example", "1.0")
    second = await keyserver.queue_upload("example", "1.0")

    assert first == second
    assert first not in {old.id, active.id}
    async with sqlite_sessionmaker() as data:
        created = await data.task(id=first).demand(RuntimeError("missing"))
    assert created.asf_uid == constants.SYSTEM_SERVICE_UID
    assert created.revision_number is None
    assert await interaction.tasks_ongoing(safe.ProjectKey("example"), safe.VersionKey("1.0"), None) == 0


def test_read_bundle_refuses_duplicate_entry_names(tmp_path: pathlib.Path) -> None:
    with pytest.warns(UserWarning), zipfile.ZipFile(tmp_path / "twice.ntb", "w") as archive:
        archive.writestr("a.asc", "one")
        archive.writestr("a.asc", "two")

    assert "same name" in (keyserver._read_bundle(tmp_path / "twice.ntb")[2] or "")


async def test_read_bundle_collects_the_signatures_inside_it(tmp_path: pathlib.Path) -> None:
    bundle = _bundle(
        tmp_path / "example-1.0.ntb",
        {
            _ARTIFACT: pgp_fixtures.EXPIRED_SUBKEY_ARTIFACT_BYTES,
            f"{_ARTIFACT}.asc": pgp_fixtures.EXPIRED_SUBKEY_DETACHED_SIGNATURE_ASC,
            "oversized.asc": b"x" * 70000,
            "unparseable.asc": b"not a signature",
        },
    )

    signatures, skipped, problem = keyserver._read_bundle(bundle)

    assert problem is None
    assert skipped == 2
    assert [(signed.member, signed.issuer) for signed in signatures] == [(f"{_ARTIFACT}.asc", _SIGNING)]


async def test_record_signers_notes_each_key_and_queues_one_upload(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    found = keyserver.Scan(signers={_PRIMARY: keyserver.Signer(_certificate(), {_SIGNING})})
    monkeypatch.setattr(keyserver, "session", lambda: contextlib.nullcontext(FakeSession()))
    monkeypatch.setattr(
        keyserver, "lookup_round", mock.AsyncMock(return_value={_PRIMARY: keyserver.Visibility.MISSING})
    )
    queue = mock.AsyncMock(return_value=7)
    monkeypatch.setattr(keyserver, "queue_upload", queue)
    recorder = recorders.RecorderStub(safe.StatePath(tmp_path, tmp_path), "keyserver", signers.CHECK_VERSION)
    recorder.constructed = True
    release = sql.Release(project_key="example", version="1.0")

    await signers._record_signers(recorder, found, release)

    queue.assert_awaited_once_with("example", "1.0")
    assert [(status, message) for status, message, _ in recorder.messages] == [
        (
            "note",
            f"Key {_PRIMARY.upper()} was not on keyserver.ubuntu.com when checked, so ATR is uploading it (task 7)",
        )
    ]


def test_render_tasks_shows_each_state() -> None:
    queued = keyserver._upload_task("example", "1.0", None)
    queued.id = 2
    finished = keyserver._upload_task("example", "1.0", None)
    finished.id = 1
    finished.status = sql.TaskStatus.COMPLETED
    finished.result = results.KeyserverUpload(keys=[_key(_PRIMARY, "visible"), _key("b" * 40, "failed", "refused")])
    failed = keyserver._upload_task("example", "1.0", None)
    failed.status = sql.TaskStatus.FAILED
    failed.error = "boom"

    assert atr.shared.keyserver.render_tasks([]) is None
    assert "has queued an upload" in str(atr.shared.keyserver.render_tasks([queued]))
    text = str(atr.shared.keyserver.render_tasks([queued, finished]))
    assert ("Visible" in text) and ("Failed" in text) and ("refused" in text) and ("Another check" in text)
    assert "boom" in str(atr.shared.keyserver.render_tasks([failed]))


async def test_scan_attributes_signatures_to_linked_committee_keys(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session], tmp_path: pathlib.Path
) -> None:
    bundle = _signed_bundle(tmp_path)
    async with sqlite_sessionmaker() as data:
        for committee in ("example", "other", "deleted"):
            data.add(sql.Committee(key=committee, name=committee))
        data.add(_certificate())
        data.add(_signing_key(_PRIMARY, is_primary=True))
        data.add(_signing_key(_SIGNING, is_primary=False))
        data.add(sql.KeyLink(committee_key="example", key_fingerprint=_PRIMARY))
        flagged = datetime.datetime.now(datetime.UTC)
        data.add(sql.KeyLink(committee_key="other", key_fingerprint=_PRIMARY, svn_removed_flagged=flagged))
        await data.commit()

        linked = await keyserver.scan(data, "example", [bundle])
        unlinked = await keyserver.scan(data, "other", [bundle])

    assert list(linked.signers) == [_PRIMARY]
    assert linked.signers[_PRIMARY].lookup_fingerprints() == {_PRIMARY, _SIGNING}
    assert (not unlinked.signers) and (unlinked.unlinked == {_SIGNING})


def test_selected_bundles_follow_what_the_tag_delivers(tmp_path: pathlib.Path) -> None:
    for name in ("maven/a.ntb", "maven/b.txt", "maven/deeper/c.ntb", "top.ntb", "nested/d.ntb"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"")

    selected = keyserver._selected_bundles(tmp_path, ["maven/", "top.ntb", "nested"])

    assert selected == [tmp_path / "maven/a.ntb", tmp_path / "top.ntb"]


async def test_signers_record_problems_as_concerns(tmp_path: pathlib.Path) -> None:
    found = keyserver.Scan(unlinked={"a" * 16}, ambiguous={"b" * 16}, skipped=1)
    recorder = recorders.RecorderStub(safe.StatePath(tmp_path, tmp_path), "keyserver", signers.CHECK_VERSION)
    recorder.constructed = True

    await signers._record_problems(recorder, found, "example")

    assert [status for status, _, _ in recorder.messages] == ["concern"] * 4
    assert "no readable signature" in recorder.messages[0][1]


@pytest.mark.parametrize(
    ("visibility", "record_age", "record_matches", "verified", "reply", "state", "posted"),
    [
        pytest.param("MISSING", None, False, True, "inserted", "uploading", True, id="new-key"),
        pytest.param("MISSING", 0, True, True, "inserted", "uploading", False, id="recent-upload-polls"),
        pytest.param("MISSING", 2, True, True, "updated", "uploading", True, id="old-upload-resends"),
        pytest.param("VISIBLE", None, False, True, "inserted", "visible", False, id="visible"),
        pytest.param("VISIBLE", 0, False, True, "updated", "uploading", True, id="changed-certificate"),
        pytest.param("UNCERTAIN", None, False, True, "inserted", "checking", False, id="uncertain-never-sends"),
        pytest.param("MISSING", None, False, False, "inserted", "failed", False, id="unverified"),
        pytest.param("MISSING", None, False, True, "invalid", "failed", True, id="invalid"),
        pytest.param("MISSING", None, False, True, "unknown", "uploading", True, id="unclear-reply"),
    ],
)
async def test_upload_task_sends_only_when_it_should(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session],
    monkeypatch: pytest.MonkeyPatch,
    visibility: str,
    record_age: int | None,
    record_matches: bool,
    verified: bool,
    reply: str,
    state: str,
    posted: bool,
) -> None:
    certificate = _certificate()
    if record_age is not None:
        digest = keyserver.certificate_digest(certificate) if record_matches else "other"
        accepted = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=record_age)
        async with sqlite_sessionmaker() as data:
            value = json.dumps({"digest": digest, "reply": "inserted", "accepted": accepted.isoformat()})
            await data.ns_text_set("keyserver_upload", _PRIMARY, value)
    found = keyserver.Scan(signers={_PRIMARY: keyserver.Signer(certificate, {_SIGNING})})
    upload = mock.AsyncMock(return_value=keyserver.Reply(reply))
    audit = mock.MagicMock()
    monkeypatch.setattr(keyserver, "session", lambda: contextlib.nullcontext(FakeSession()))
    monkeypatch.setattr(
        keyserver, "lookup_round", mock.AsyncMock(return_value={_PRIMARY: keyserver.Visibility[visibility]})
    )
    monkeypatch.setattr(keyserver, "verify", mock.AsyncMock(return_value=verified))
    monkeypatch.setattr(keyserver, "upload", upload)
    monkeypatch.setattr(keyupload.storage, "audit", audit)

    monkeypatch.setattr(keyserver, "eligible", mock.AsyncMock(return_value=True))

    keys = await keyupload._keys(found, None, _run())

    assert [key.state for key in keys] == [state]
    assert upload.await_count == (1 if posted else 0)
    assert audit.called == (posted and keyserver.Reply(reply).accepted)


async def test_upload_classifies_the_keyserver_reply() -> None:
    certificate = _certificate()
    cases = [
        (FakeResponse(200, b'{"inserted": ["x"]}'), keyserver.Reply.INSERTED),
        (FakeResponse(200, b'{"ignored": ["x"]}'), keyserver.Reply.IGNORED),
        (FakeResponse(200, b'{"invalid": ["x"], "inserted": []}'), keyserver.Reply.INVALID),
        (FakeResponse(400), keyserver.Reply.INVALID),
        (FakeResponse(429), keyserver.Reply.UNKNOWN),
        (FakeResponse(200, b'{"inserted": ["x"]}' + b" " * 70000), keyserver.Reply.UNKNOWN),
        (FakeResponse(502), keyserver.Reply.UNKNOWN),
        (FakeResponse(200, b"not json"), keyserver.Reply.UNKNOWN),
        (aiohttp.ClientConnectionError("refused"), keyserver.Reply.UNKNOWN),
    ]
    for reply, expected in cases:
        session = FakeSession(post=reply)
        assert await keyserver.upload(session, certificate) == expected
    assert session.posts[0]["options"] == "mr"


async def test_upload_is_queued_when_svn_publication_completes(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "svn_publish_kind", lambda: config.SvnPublishKind.LOCAL_REPOSITORY)
    monkeypatch.setattr(keyserver, "enabled", mock.AsyncMock(return_value=True))
    async with sqlite_sessionmaker() as data:
        publication = sql.Task(
            task_type=sql.TaskType.SVN_PUBLISH,
            task_args={"asf_uid": "alice", "project_key": "example", "version_key": "1.0", "revision_number": "00003"},
            asf_uid="alice",
            status=sql.TaskStatus.ACTIVE,
            started=datetime.datetime.now(datetime.UTC),
            pid=os.getpid(),
        )
        data.add(publication)
        await data.commit()
        result = results.SvnPublish(kind="svn_publish", svn_revision=42, message="Published")
        await worker._task_result_process(publication.id, result, task.COMPLETED)
        uploads = await data.task(task_type=sql.TaskType.KEYSERVER_UPLOAD).all()

    assert len(uploads) == 1
    assert uploads[0].task_args["publish_task_id"] == publication.id
    assert uploads[0].revision_number is None


async def test_verify_needs_a_signature_that_checks_out(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(keyserver.paths, "get_tmp_dir", lambda: SimpleNamespace(path=scratch))
    genuine = _signed_bundle(tmp_path)
    forged = _bundle(
        tmp_path / "forged.ntb",
        {_ARTIFACT: b"something else", f"{_ARTIFACT}.asc": pgp_fixtures.EXPIRED_SUBKEY_DETACHED_SIGNATURE_ASC},
    )

    assert await keyserver.verify(_signer(genuine))
    assert not await keyserver.verify(_signer(forged))
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize(
    ("member", "saved"),
    [pytest.param(True, True, id="pmc-member"), pytest.param(False, False, id="admin-without-membership")],
)
async def test_only_a_pmc_member_changes_the_keyserver_setting(
    monkeypatch: pytest.MonkeyPatch, member: bool, saved: bool
) -> None:
    committee = sql.Committee(key="example", committers=["alice"], committee_members=["alice"] if member else [])
    project = sql.Project(key="example", name="Example", committee=committee)
    authorisation = mock.MagicMock(asf_uid="alice")
    authorisation.is_member_of.return_value = member
    data = mock.MagicMock()
    data.project.return_value.demand = mock.AsyncMock(return_value=project)
    setter = mock.AsyncMock(return_value=True)
    monkeypatch.setattr(atr.post.projects.storage, "write", functools.partial(_write, authorisation, data))
    monkeypatch.setattr(atr.storage.writers.project.CommitteeMember, "keyserver_upload_set", setter)
    session = mock.Mock(is_admin=True)
    session.redirect = mock.AsyncMock(return_value="redirected")
    keyserver_form = form.validate(atr.shared.projects.KeyserverUploadForm, {"csrf_token": "token", "enabled": "on"})
    handler = inspect.getclosurevars(inspect.unwrap(atr.post.projects.keyserver)).nonlocals["func"]

    assert await handler(session, "project/keyserver", safe.ProjectKey("example"), keyserver_form) == "redirected"

    assert setter.await_count == (1 if saved else 0)
    assert ("success" if saved else "error") in session.redirect.await_args.kwargs


async def test_writer_turns_the_setting_on_and_checks_drafts_on_each_save(monkeypatch: pytest.MonkeyPatch) -> None:
    options = sql.ProjectSecurityOptions(project_key="example")
    draft = sql.Release(project_key="example", version="1.0")
    monkeypatch.setattr(sql.Release, "latest_revision_number", "00004", raising=False)
    draft_checks = mock.AsyncMock()
    monkeypatch.setattr(atr.storage.writers.project.tasks, "draft_checks", draft_checks)
    writer, data, write_as = _writer(options)
    data.release.return_value.all = mock.AsyncMock(return_value=[draft])

    assert await writer.keyserver_upload_set(safe.ProjectKey("example"), True) is True
    assert await writer.keyserver_upload_set(safe.ProjectKey("example"), True) is False

    assert options.keyserver_upload is True
    write_as.append_to_audit_log.assert_called_once()
    assert write_as.append_to_audit_log.call_args.kwargs["keyserver_upload"] is True
    assert draft_checks.await_count == 2
    assert draft_checks.await_args.kwargs["suffix_filter"] == [".ntb"]


async def test_lookup_needs_an_armored_key_in_the_reply() -> None:
    session = FakeSession()
    session.get = lambda url, params, allow_redirects: FakeResponse(200, b"<html>Error</html>")

    assert await keyserver._lookup_once(session, _PRIMARY) is None


@pytest.mark.parametrize("reason", ["expired", "disabled", "held", "stale-publication"])
async def test_upload_handler_makes_no_request_when_it_must_stop(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    session = mock.MagicMock(side_effect=AssertionError("No keyserver request was expected"))
    monkeypatch.setattr(keyserver, "session", session)
    monkeypatch.setattr(keyserver, "enabled", mock.AsyncMock(return_value=reason != "disabled"))
    monkeypatch.setattr(keyserver, "held", mock.AsyncMock(return_value=reason == "held"))
    phase = (
        sql.ReleasePhase.RELEASE_PREVIEW
        if (reason == "stale-publication")
        else sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT
    )
    async with sqlite_sessionmaker() as data:
        await _release_rows(data, phase)
        publication = sql.Task(
            task_type=sql.TaskType.SVN_PUBLISH,
            asf_uid="alice",
            task_args={"asf_uid": "alice", "project_key": "example", "version_key": "1.0", "revision_number": "00009"},
        )
        data.add(publication)
        await data.commit()
        row = _claimed_upload_task(publication.id if (reason == "stale-publication") else None)
        if reason == "expired":
            row.added = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)
        data.add(row)
        await data.commit()

    outcome = await keyupload.upload(row.task_args, task_id=row.id)

    session.assert_not_called()
    assert outcome.message


async def test_upload_handler_posts_once_then_polls_until_visible(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    async with sqlite_sessionmaker() as data:
        await _release_rows(data, sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT)
        row = _claimed_upload_task(None)
        data.add(row)
        await data.commit()
    found = keyserver.Scan(signers={_PRIMARY: keyserver.Signer(_certificate(), {_SIGNING})})
    seen = {"now": keyserver.Visibility.MISSING}
    upload = mock.AsyncMock(return_value=keyserver.Reply.INSERTED)
    monkeypatch.setattr(keyserver, "enabled", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(keyserver, "held", mock.AsyncMock(return_value=False))
    monkeypatch.setattr(keyserver, "eligible", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(keyserver, "verify", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(keyserver, "upload", upload)
    monkeypatch.setattr(keyserver, "session", lambda: contextlib.nullcontext(FakeSession()))
    monkeypatch.setattr(keyserver, "selected_bundles", mock.AsyncMock(return_value=[]))
    monkeypatch.setattr(keyserver, "scan", mock.AsyncMock(return_value=found))
    monkeypatch.setattr(keyserver, "lookup_round", mock.AsyncMock(side_effect=lambda *_: {_PRIMARY: seen["now"]}))
    monkeypatch.setattr(keyupload.paths, "release_directory", lambda _release: SimpleNamespace(path=tmp_path))
    monkeypatch.setattr(keyupload.storage, "audit", mock.MagicMock())

    for _ in range(2):
        with pytest.raises(task.DeferredError) as deferred:
            await keyupload.upload(row.task_args, task_id=row.id)
        await worker._task_defer(row.id, seconds=1, checkpoint=deferred.value.result)
        await _reclaim(sqlite_sessionmaker, row.id)
    seen["now"] = keyserver.Visibility.VISIBLE
    outcome = await keyupload.upload(row.task_args, task_id=row.id)

    assert upload.await_count == 1
    assert [key.state for key in outcome.keys] == ["visible"]


@pytest.mark.parametrize(
    ("previous", "draft", "eligible", "state", "posted"),
    [
        pytest.param("failed", True, True, "failed", False, id="failure-is-final"),
        pytest.param(None, False, True, "visible", False, id="changed-outside-draft"),
        pytest.param(None, True, False, "failed", False, id="no-longer-eligible"),
    ],
)
async def test_upload_task_holds_back_when_it_should(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session],
    monkeypatch: pytest.MonkeyPatch,
    previous: str | None,
    draft: bool,
    eligible: bool,
    state: str,
    posted: bool,
) -> None:
    accepted = datetime.datetime.now(datetime.UTC).isoformat()
    async with sqlite_sessionmaker() as data:
        await data.ns_text_set(
            "keyserver_upload", _PRIMARY, json.dumps({"digest": "old", "reply": "inserted", "accepted": accepted})
        )
    visibility = keyserver.Visibility.MISSING if (eligible is False) else keyserver.Visibility.VISIBLE
    found = keyserver.Scan(signers={_PRIMARY: keyserver.Signer(_certificate(), {_SIGNING})})
    upload = mock.AsyncMock(return_value=keyserver.Reply.INSERTED)
    monkeypatch.setattr(keyserver, "session", lambda: contextlib.nullcontext(FakeSession()))
    monkeypatch.setattr(keyserver, "lookup_round", mock.AsyncMock(return_value={_PRIMARY: visibility}))
    monkeypatch.setattr(keyserver, "verify", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(keyserver, "eligible", mock.AsyncMock(return_value=eligible))
    monkeypatch.setattr(keyserver, "upload", upload)
    earlier = results.KeyserverUpload(keys=[_key(_PRIMARY, previous)]) if (previous is not None) else None

    keys = await keyupload._keys(found, earlier, _run(draft))

    assert [key.state for key in keys] == [state]
    assert upload.await_count == (1 if posted else 0)


def _bundle(path: pathlib.Path, members: dict[str, bytes | str]) -> pathlib.Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return path


def _certificate() -> sql.SigningCertificate:
    return sql.SigningCertificate(fingerprint=_PRIMARY, ascii_armored_key=pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC)


def _key(fingerprint: str, state: str, reason: str = "") -> results.KeyserverKey:
    since = datetime.datetime.now(datetime.UTC).isoformat()
    return results.KeyserverKey.model_validate(
        {"fingerprint": fingerprint, "state": state, "since": since, "reason": reason}
    )


def _check_arguments(recorder: recorders.RecorderStub, rel_path: str) -> checks.FunctionArguments:
    return checks.FunctionArguments(
        recorder=functools.partial(_recorder, recorder),
        asf_uid="alice",
        project_key=safe.ProjectKey("example"),
        version_key=safe.VersionKey("1.0"),
        revision_number=safe.RevisionNumber("00001"),
        primary_rel_path=safe.RelPath(rel_path),
        extra_args={},
    )


def _claimed_upload_task(publish_task_id: int | None) -> sql.Task:
    row = keyserver._upload_task("example", "1.0", publish_task_id)
    row.status = sql.TaskStatus.ACTIVE
    row.started = datetime.datetime.now(datetime.UTC)
    row.pid = os.getpid()
    return row


async def _reclaim(sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session], task_id: int) -> None:
    async with sessionmaker() as data:
        row = await data.task(id=task_id).demand(RuntimeError("missing"))
        row.status = sql.TaskStatus.ACTIVE
        row.started = datetime.datetime.now(datetime.UTC)
        row.pid = os.getpid()
        await data.commit()


async def _linked_key_rows(data: db.Session) -> None:
    data.add(sql.ProjectSecurityOptions(project_key="example", keyserver_upload=True))
    data.add(_certificate())
    data.add(_signing_key(_PRIMARY, is_primary=True))
    data.add(_signing_key(_SIGNING, is_primary=False))
    await data.flush()
    data.add(sql.KeyLink(committee_key="example", key_fingerprint=_PRIMARY))
    await data.commit()


async def _recorder(recorder: recorders.RecorderStub, _version: str | None = None) -> recorders.RecorderStub:
    return recorder


async def _release_rows(data: db.Session, phase: sql.ReleasePhase) -> None:
    data.add(sql.Committee(key="example", name="example"))
    data.add(sql.Project(key="example", name="Example", committee_key="example"))
    data.add(
        sql.Release(
            key="example-1.0",
            project_key="example",
            version="1.0",
            created=datetime.datetime.now(datetime.UTC),
            phase=phase,
        )
    )
    data.add(sql.Revision(release_key="example-1.0", asfuid="alice", phase=phase))
    await data.commit()


def _run(draft: bool = True) -> keyupload.Run:
    deadline = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
    return keyupload.Run(
        release_key="example-1.0", project_key="example", committee_key="example", draft=draft, deadline=deadline
    )


def _signed_bundle(directory: pathlib.Path) -> pathlib.Path:
    return _bundle(
        directory / "example-1.0.ntb",
        {
            _ARTIFACT: pgp_fixtures.EXPIRED_SUBKEY_ARTIFACT_BYTES,
            f"{_ARTIFACT}.asc": pgp_fixtures.EXPIRED_SUBKEY_DETACHED_SIGNATURE_ASC,
        },
    )


def _signer(bundle: pathlib.Path) -> keyserver.Signer:
    signatures, _, _ = keyserver._read_bundle(bundle)
    return keyserver.Signer(_certificate(), {_SIGNING}, signatures)


def _signing_key(fingerprint: str, is_primary: bool) -> sql.SigningKey:
    return sql.SigningKey(
        fingerprint=fingerprint,
        certificate_fingerprint=_PRIMARY,
        is_primary=is_primary,
        key_id=fingerprint[-16:],
        algorithm=22,
        length=256,
        created=datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC),
    )


def _writer(
    options: sql.ProjectSecurityOptions | None,
) -> tuple[atr.storage.writers.project.CommitteeMember, mock.MagicMock, SimpleNamespace]:
    project = sql.Project(key="example", name="Example", committee_key="example")
    data = mock.MagicMock()
    data.project.return_value.demand = mock.AsyncMock(return_value=project)
    data.project_security_options.return_value.get = mock.AsyncMock(return_value=options)
    data.begin_immediate = mock.AsyncMock()
    data.commit = mock.AsyncMock()
    data.rollback = mock.AsyncMock()
    write_as = SimpleNamespace(append_to_audit_log=mock.MagicMock())
    writer = object.__new__(atr.storage.writers.project.CommitteeMember)
    writer._CommitteeMember__data = data
    writer._CommitteeMember__write_as = write_as
    writer._CommitteeMember__asf_uid = "alice"
    writer._CommitteeMember__committee_key = "example"
    return writer, data, write_as


@contextlib.asynccontextmanager
async def _write(authorisation: object, data: object, _session: object) -> AsyncIterator[storage.Write]:
    yield storage.Write(authorisation, data)
