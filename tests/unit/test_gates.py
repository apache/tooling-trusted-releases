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
import types
import unittest.mock as mock
from collections.abc import AsyncIterator
from typing import Final

import pytest
import quart
import sqlalchemy.ext.asyncio
import sqlalchemy.pool
import sqlmodel

import atr.attestable as attestable
import atr.config as config
import atr.db as db
import atr.gates as gates
import atr.ldap as ldap
import atr.models.sql as sql
import atr.sessions as sessions
import atr.storage as storage
import atr.storage.writers as writers

_GATE = sql.GateConfig(
    repository_id=1,
    repository="o/r",
    committee_key="tooling",
    environment="pypi",
    workflow=".github/workflows/publish.yml",
    event="push",
    ref_type="tag",
    ref_pattern="v[0-9]*",
    notify="dev@tooling.apache.org",
)
_GO_GATE: Final = sql.GateConfig(
    repository_id=1,
    repository="o/r",
    committee_key="tooling",
    environment="",
    workflow="",
    event=gates.GO_TAG,
    ref_type="tag",
    ref_pattern="v*",
    notify="dev@tooling.apache.org",
    status=sql.GateStatus.APPROVED,
)
_RUN = {"repository": {"id": 1}, "path": ".github/workflows/publish.yml", "event": "push", "head_branch": "v0.0.1"}
_HEAD_SHA: Final = "0123456789abcdef0123456789abcdef01234567"
_GRANT: Final = (
    "POST",
    "/repos/o/r/check-runs",
    {"name": "ATR release", "head_sha": _HEAD_SHA, "conclusion": "success"},
)
_WITHDRAW: Final = ("PATCH", "/repos/o/r/check-runs/7", {"conclusion": "failure"})
_CANDIDATE: Final = sql.ReleasePhase.RELEASE_CANDIDATE
_PREVIEW: Final = sql.ReleasePhase.RELEASE_PREVIEW


@pytest.fixture
async def sqlite_sessionmaker() -> AsyncIterator[sqlalchemy.ext.asyncio.async_sessionmaker[db.Session]]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )
    async with engine.begin() as connection:
        await connection.run_sync(sqlmodel.SQLModel.metadata.create_all)
    yield sqlalchemy.ext.asyncio.async_sessionmaker(engine, class_=db.Session, expire_on_commit=False)
    await engine.dispose()


@pytest.mark.parametrize(
    ("repository", "phases", "upload_run_id", "voted_hash", "approve", "status"),
    [
        ("apache/tooling-asf-example", (_PREVIEW,), "1", "h1", True, sql.GateStatus.PENDING),
        ("apache/tooling-asf-example", (_CANDIDATE,), "1", "h1", True, None),
        ("apache/tooling-asf-example", (_CANDIDATE,), "1", "h1", False, sql.GateStatus.REJECTED),
        ("apache/tooling-asf-example", (_PREVIEW,), "2", "h1", True, None),
        ("apache/tooling-asf-example", (_PREVIEW,), "1", "h2", True, None),
        ("apache/tooling-asf-example", (_PREVIEW, _CANDIDATE), "1", "h1", True, None),
        ("apache/tooling-noisy-secrets", (_CANDIDATE,), "1", "h1", True, sql.GateStatus.PENDING),
    ],
)
async def test_decide_waits_for_the_vote(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session],
    monkeypatch: pytest.MonkeyPatch,
    repository: str,
    phases: tuple[sql.ReleasePhase, ...],
    upload_run_id: str,
    voted_hash: str,
    approve: bool,
    status: sql.GateStatus | None,
) -> None:
    monkeypatch.setattr(gates, "eligible", mock.AsyncMock(return_value={"alice", "bob"}))
    session = types.SimpleNamespace(uid="alice", admin_uid=None, mfa=True)
    monkeypatch.setattr(sessions, "read", mock.AsyncMock(return_value=session))
    payload = types.SimpleNamespace(repository="apache/tooling-asf-example", run_id=upload_run_id)
    monkeypatch.setattr(attestable, "latest_github_tp_revision", mock.AsyncMock(return_value=("00001", payload)))
    snapshots = {
        "00001": types.SimpleNamespace(paths={"asfexample-0.0.7.tar.gz": "h1"}),
        "00002": types.SimpleNamespace(
            paths={"asfexample-0.0.7.tar.gz": voted_hash, "asfexample-0.0.7.tar.gz.asc": "h3"}
        ),
    }
    monkeypatch.setattr(
        attestable, "load", mock.AsyncMock(side_effect=lambda _p, _v, revision: snapshots[str(revision)])
    )
    created = datetime.datetime(2026, 12, 17, tzinfo=datetime.UTC)
    async with sqlite_sessionmaker() as data:
        data.add(sql.Committee(key="tooling", name="Tooling"))
        data.add(
            sql.Project(
                key="tooling-asfexample",
                name="Apache Tooling ASF Example",
                committee_key="tooling",
                repositories=["https://github.com/apache/tooling-asf-example"],
            )
        )
        data.add(
            sql.ProjectSecurityOptions(
                project_key="tooling-asfexample", github_upload_workflow_paths=[".github/workflows/publish.yml"]
            )
        )
        for index, phase in enumerate(phases):
            data.add(
                sql.Release(
                    project_key="tooling-asfexample",
                    version=f"0.0.{7 + index}",
                    phase=phase,
                    created=created,
                    voted_revision_number="00002",
                )
            )
        gate = sql.GateConfig(
            repository_id=1,
            repository=repository,
            committee_key="tooling",
            environment="pypi",
            workflow=".github/workflows/publish.yml",
            event="push",
            ref_type="tag",
            ref_pattern="v[0-9]*",
            status=sql.GateStatus.APPROVED,
            decided=created,
        )
        request = sql.GateRequest(
            repository_id=1, run_id=1, run_attempt=1, head_sha=_HEAD_SHA, ref="refs/tags/v0.0.7", actor="sbp"
        )
        data.add_all([gate, request])
        await data.commit()
        write = types.SimpleNamespace(authorisation=types.SimpleNamespace(is_asfquart_session=True))
        write_as = types.SimpleNamespace(asf_uid="alice", append_to_audit_log=mock.Mock())
        writer = writers.gates.FoundationCommitter(write, write_as, data)

        if status is None:
            with pytest.raises(storage.AccessError, match="ATR vote"):
                await writer.decide(request.id, approve)
        else:
            assert await writer.decide(request.id, approve) == status


async def test_eligible(monkeypatch: pytest.MonkeyPatch) -> None:
    groups = {ldap.LDAP_TOOLING_SERVICE_BASE: {"a", "b"}, ldap.LDAP_INFRASTRUCTURE_SERVICE_BASE: {"b", "c", "d"}}
    monkeypatch.setattr(ldap, "group_members", mock.AsyncMock(side_effect=groups.get))
    monkeypatch.setattr(ldap, "is_active", mock.AsyncMock(side_effect={"a", "b", "c"}.__contains__))
    assert await gates.eligible("tooling", "apache/tooling-noisy-secrets") == {"a", "b"}
    assert await gates.eligible("tooling", "apache/infrastructure-asfquart") == {"a", "b", "c"}


async def test_go_tag_request_needs_two_approvals(
    sqlite_sessionmaker: sqlalchemy.ext.asyncio.async_sessionmaker[db.Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gates, "eligible", mock.AsyncMock(return_value={"alice", "bob"}))
    monkeypatch.setattr(gates, "tag_problem", mock.AsyncMock(return_value=None))
    session = types.SimpleNamespace(uid="alice", admin_uid=None, mfa=True)
    monkeypatch.setattr(sessions, "read", mock.AsyncMock(return_value=session))
    write = types.SimpleNamespace(authorisation=types.SimpleNamespace(is_asfquart_session=True))
    async with sqlite_sessionmaker() as data:
        data.add(
            sql.GateConfig(**{**_GO_GATE.model_dump(), "decided": datetime.datetime(2026, 12, 18, tzinfo=datetime.UTC)})
        )
        await data.commit()
        alice = writers.gates.FoundationCommitter(
            write, types.SimpleNamespace(asf_uid="alice", append_to_audit_log=mock.Mock()), data
        )
        with pytest.raises(storage.AccessError, match="does not match"):
            await alice.request_tag(1, "1.2.3", _HEAD_SHA)
        await alice.request_tag(1, "v1.2.3", _HEAD_SHA)
        request = await data.gate_request(ref="refs/tags/v1.2.3").demand(RuntimeError("No request"))
        assert request.run_id is None
        assert await alice.decide(request.id, True) == sql.GateStatus.PENDING
        session.uid = "bob"
        bob = writers.gates.FoundationCommitter(
            write, types.SimpleNamespace(asf_uid="bob", append_to_audit_log=mock.Mock()), data
        )
        assert await bob.decide(request.id, True) == sql.GateStatus.APPROVED
        tasks = await data.task().all()
    assert [task.task_type for task in tasks] == [sql.TaskType.MESSAGE_SEND, sql.TaskType.GATE_DECISION]


async def test_may_start(monkeypatch: pytest.MonkeyPatch) -> None:
    eligible = mock.AsyncMock(return_value={"member"})
    monkeypatch.setattr(gates, "eligible", eligible)
    assert await gates._may_start(_GATE, "member")
    assert not await gates._may_start(_GATE, "other")
    assert not await gates._may_start(_GATE, None)
    eligible.side_effect = ldap.UnavailableError("down")
    assert not await gates._may_start(_GATE, "member")


def test_notice_omits_asf_uid() -> None:
    request = sql.GateRequest(
        repository_id=1,
        run_id=2,
        run_attempt=1,
        head_sha="0" * 40,
        ref="refs/tags/v0.0.1",
        actor="alice-gh",
        actor_asf_uid="alice-asf",
        status=sql.GateStatus.REJECTED,
    )
    notice = gates._notice(_GATE, request)
    assert "Started by: alice-gh on GitHub\n" in notice.body
    assert notice.subject.startswith("Automatically rejected: ")
    assert "alice-asf" not in notice.subject + notice.body


def test_pattern_supported() -> None:
    assert gates.pattern_supported("v[0-9]*")
    assert gates.pattern_supported("release/**/*")
    assert not gates.pattern_supported("v[!0-9]*")
    assert not gates.pattern_supported("v[--!!]*")
    assert not gates.pattern_supported("v[^0-9]*")
    assert not gates.pattern_supported("release/**")
    assert not gates.pattern_supported("./v*")


def test_repository_supported() -> None:
    assert gates.repository_supported("tooling", "apache/tooling")
    assert gates.repository_supported("tooling", "apache/tooling-noisy-secrets")
    assert gates.repository_supported("tooling", "apache/infrastructure-asfquart")
    assert not gates.repository_supported("tooling", "apache/toolingx")
    assert not gates.repository_supported("tooling", "apache/infrastructure")
    assert not gates.repository_supported("tooling", "other/tooling-x")
    assert not gates.repository_supported("other", "apache/infrastructure-asfquart")


def test_run_problem() -> None:
    assert gates.run_problem(_GATE, 1, _RUN) is None
    assert gates.run_problem(_GATE, 2, _RUN) is not None
    assert gates.run_problem(_GATE, 1, {**_RUN, "path": ".github/workflows/other.yml"}) is not None
    assert gates.run_problem(_GATE, 1, {**_RUN, "event": "workflow_dispatch"}) is not None
    assert gates.run_problem(_GATE, 1, {**_RUN, "head_branch": "main"}) is not None
    assert gates.run_problem(_GATE, 1, {**_RUN, "head_branch": "v-test"}) is not None
    assert gates.run_problem(_GATE, 1, {**_RUN, "head_branch": "evil/v0.0.1"}) is not None


@pytest.mark.parametrize(
    ("status", "age", "tag_exists", "marks", "team", "seconds", "calls"),
    [
        (sql.GateStatus.APPROVED, 0, False, [], {"alice", "bob"}, 30, [_GRANT]),
        (sql.GateStatus.APPROVED, 0, False, [7], {"alice", "bob"}, 30, []),
        (sql.GateStatus.APPROVED, 0, True, [7], {"alice", "bob"}, None, [_WITHDRAW]),
        (sql.GateStatus.APPROVED, 2, False, [7], {"alice", "bob"}, None, [_WITHDRAW]),
        (sql.GateStatus.APPROVED, 0, False, [7], {"alice"}, None, [_WITHDRAW]),
        (sql.GateStatus.REJECTED, 0, False, [], {"alice", "bob"}, None, []),
    ],
)
async def test_send_tag_decision(
    monkeypatch: pytest.MonkeyPatch,
    status: sql.GateStatus,
    age: int,
    tag_exists: bool,
    marks: list[int],
    team: set[str],
    seconds: int | None,
    calls: list[tuple[str, str, dict[str, str]]],
) -> None:
    github = mock.AsyncMock()
    monkeypatch.setattr(gates, "_github", github)
    monkeypatch.setattr(gates, "_installation_token", mock.AsyncMock(return_value="token"))
    monkeypatch.setattr(gates, "_marks", mock.AsyncMock(return_value=marks))
    monkeypatch.setattr(gates, "_tag_exists", mock.AsyncMock(return_value=tag_exists))
    monkeypatch.setattr(gates, "eligible", mock.AsyncMock(return_value=team))
    request = sql.GateRequest(
        id=1,
        repository_id=1,
        head_sha=_HEAD_SHA,
        ref="refs/tags/v1.2.3",
        actor="alice",
        status=status,
        decisions={"alice": True, "bob": status == sql.GateStatus.APPROVED},
        decided=datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=age),
    )
    assert await gates._send_tag_decision(_GO_GATE, request) == seconds
    assert [(call.args[0], call.args[1], call.args[3]) for call in github.call_args_list] == calls


def test_signature_valid() -> None:
    header = "sha256=dc46983557fea127b43af721467eb9b3fde2338fe3e14f51952aa8478c13d355"
    assert gates.signature_valid("secret", b"body", header)
    assert not gates.signature_valid("secret", b"other", header)
    assert not gates.signature_valid("secret", b"body", "")


def test_tag_supported() -> None:
    assert gates.tag_supported("v1.2.3", "v*")
    assert gates.tag_supported("sdks/v2.69.0", "sdks/v*")
    assert not gates.tag_supported("1.2.3", "v*")
    assert not gates.tag_supported("../v1.2.3", "**/v*")
    assert not gates.tag_supported("sdks//v2.69.0", "sdks/v*")
    assert not gates.tag_supported("v1.2.3\n", "v*")
    assert not gates.tag_supported("v1..2", "v*")
    assert not gates.tag_supported("v1 2", "v*")


def test_team() -> None:
    tooling = ldap.LDAP_TOOLING_SERVICE_BASE
    assert gates.team("tooling", "apache/tooling-noisy-secrets") == [tooling]
    assert gates.team("tooling", "apache/infrastructure-asfquart") == [tooling, ldap.LDAP_INFRASTRUCTURE_SERVICE_BASE]


def test_tally() -> None:
    eligible = {"a", "b"}
    assert gates.tally({"a": True}, eligible) == sql.GateStatus.PENDING
    assert gates.tally({"a": True, "c": True}, eligible) == sql.GateStatus.PENDING
    assert gates.tally({"a": True, "b": True}, eligible) == sql.GateStatus.APPROVED
    assert gates.tally({"a": True, "b": False}, eligible) == sql.GateStatus.REJECTED


async def test_webhook_answers_before_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()
    recorded: list[object] = []

    async def record(payload: object) -> None:
        await release.wait()
        recorded.append(payload)

    settings = types.SimpleNamespace(GITHUB_APP_WEBHOOK_SECRET="secret", GITHUB_APP_ID="1")
    monkeypatch.setattr(config, "get", lambda: settings)
    monkeypatch.setattr(gates, "_record", record)
    app = quart.Quart(__name__)
    app.add_url_rule("/webhook", view_func=gates.webhook, methods=["POST"])
    body = b'{"action": "requested"}'
    signature = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": "deployment_protection_rule", "X-Hub-Signature-256": signature}
    response = await asyncio.wait_for(app.test_client().post("/webhook", data=body, headers=headers), 5)
    assert response.status_code == 202
    release.set()
    await asyncio.gather(*app.background_tasks)
    assert recorded == [{"action": "requested"}]
