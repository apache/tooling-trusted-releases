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

import unittest.mock as mock
from types import SimpleNamespace
from typing import Final

import pytest

import atr.config as config
import atr.models.args as args
import atr.models.safe as safe
import atr.models.sql as sql
import atr.shared.voting as voting_shared
import atr.storage as storage
import atr.storage.writers.vote as vote_writer

INTERNAL_PUBLISH_URL: Final[str] = "https://internal.example.invalid/repos/dist/atr"


async def test_automatic_publish_failure_reloads_caller_objects(monkeypatch) -> None:
    monkeypatch.setattr(config.get(), "SVN_PUBLISH_URL", INTERNAL_PUBLISH_URL, raising=False)
    data = mock.MagicMock()
    data.refresh = mock.AsyncMock()
    release_writer = SimpleNamespace(
        publish_to_svn=mock.AsyncMock(side_effect=storage.AccessError("A newer revision appeared", status=409))
    )
    write_as = SimpleNamespace(release=release_writer)
    writer = object.__new__(vote_writer.ReleaseManager)
    writer._ReleaseManager__data = data
    writer._ReleaseManager__write_as = write_as
    writer._ReleaseManager__asf_uid = "resolver"
    task = sql.Task(
        status=sql.TaskStatus.QUEUED,
        task_type=sql.TaskType.VOTE_INITIATE,
        task_args={"automatic_publish_when_resolved": True, "initiator_id": "resolver"},
        asf_uid="resolver",
    )
    revision_number = safe.RevisionNumber("00001")
    release = sql.Release(key="example-1.0", project_key="example", version="1.0")

    enqueue = getattr(writer, "_ReleaseManager__enqueue_automatic_svn_publish")
    error = await enqueue(
        safe.ProjectKey("example"),
        safe.VersionKey("1.0"),
        revision_number,
        task,
        release,
    )

    assert error is not None
    assert "A newer revision appeared" in error
    assert [call.args[0] for call in data.refresh.await_args_list] == [release, task]


async def test_automatic_publish_uses_carried_original_initiator(monkeypatch) -> None:
    monkeypatch.setattr(config.get(), "SVN_PUBLISH_URL", INTERNAL_PUBLISH_URL, raising=False)
    release_writer = SimpleNamespace(publish_to_svn=mock.AsyncMock())
    write_as = SimpleNamespace(release=release_writer)
    writer = object.__new__(vote_writer.ReleaseManager)
    writer._ReleaseManager__write_as = write_as
    writer._ReleaseManager__asf_uid = "resolver"
    task = sql.Task(
        status=sql.TaskStatus.QUEUED,
        task_type=sql.TaskType.VOTE_INITIATE,
        task_args={
            "automatic_publish_when_resolved": True,
            "automatic_publish_asf_uid": "alice",
            "initiator_id": "resolver",
            "download_path_suffix": "example-1.0",
        },
        asf_uid="resolver",
    )
    revision_number = safe.RevisionNumber("00001")

    release = sql.Release(key="example-1.0", project_key="example", version="1.0")

    enqueue = getattr(writer, "_ReleaseManager__enqueue_automatic_svn_publish")
    await enqueue(
        safe.ProjectKey("example"),
        safe.VersionKey("1.0"),
        revision_number,
        task,
        release,
    )

    release_writer.publish_to_svn.assert_awaited_once_with(
        safe.ProjectKey("example"),
        safe.VersionKey("1.0"),
        revision_number,
        safe.RelPath("example-1.0"),
        publisher_asf_uid="alice",
    )


def test_initiate_args_carry_publish_fields() -> None:
    payload = args.Initiate(
        release_key="example-1.0",
        email_to="dev@example.apache.org",
        vote_duration=72,
        initiator_id="alice",
        initiator_fullname="Alice",
        subject="[VOTE] Release example 1.0",
        body="Please vote.",
        vote_seq=1,
        automatic_publish_when_resolved=True,
        download_path_suffix="example-1.0",
    )
    json_dump = payload.model_dump(mode="json")
    restored = args.Initiate.model_validate(json_dump)

    assert json_dump["automatic_publish_when_resolved"] is True
    assert json_dump["download_path_suffix"] == "example-1.0"
    assert restored.automatic_publish_when_resolved is True
    assert str(restored.download_path_suffix) == "example-1.0"


async def test_start_rejects_automatic_publish_for_expedited(monkeypatch) -> None:
    monkeypatch.setattr(config.get(), "SVN_PUBLISH_URL", INTERNAL_PUBLISH_URL, raising=False)
    data = mock.MagicMock()
    data.begin_immediate = mock.AsyncMock()
    data.commit = mock.AsyncMock()
    data.rollback = mock.AsyncMock()
    committee = SimpleNamespace(
        key="example",
        list_domain="example.apache.org",
        is_podling=False,
        committee_members=["alice"],
        effective_automatic_vote_resolution=False,
    )
    release = SimpleNamespace(
        key="example-1.0",
        project_key="example",
        project=SimpleNamespace(status=sql.ProjectStatus.ACTIVE, is_active=True),
        committee=committee,
        expedited=True,
        podling_thread_id=None,
    )
    data.release = mock.MagicMock(return_value=SimpleNamespace(demand=mock.AsyncMock(return_value=release)))
    data.project = mock.MagicMock(
        return_value=SimpleNamespace(get=mock.AsyncMock(return_value=SimpleNamespace(committee=committee)))
    )
    release_writer = SimpleNamespace(
        start_vote_no_commit=mock.AsyncMock(
            return_value=(release, 1, sql.VoteMode.TRUSTED, safe.RevisionNumber("00001"))
        ),
    )
    write_as = SimpleNamespace(
        release=release_writer,
        append_to_audit_log=mock.MagicMock(),
        distributions=SimpleNamespace(staging_repositories_ensure_unchanged=mock.AsyncMock()),
    )
    writer = object.__new__(vote_writer.ReleaseManager)
    writer._ReleaseManager__data = data
    writer._ReleaseManager__write_as = write_as
    writer._ReleaseManager__asf_uid = "alice"

    with pytest.raises(storage.AccessError) as exc_info:
        await writer.start(
            "dev@example.apache.org",
            safe.ProjectKey("example"),
            safe.VersionKey("1.0"),
            0,
            "[VOTE] Release example 1.0",
            "Please vote.",
            "Alice",
            promote=True,
            automatic_publish_when_resolved=True,
        )

    assert exc_info.value.status == 403
    data.rollback.assert_awaited_once()


async def test_start_forces_automation_in_trusted_mode(monkeypatch) -> None:
    monkeypatch.setattr(config.get(), "SVN_PUBLISH_URL", INTERNAL_PUBLISH_URL, raising=False)
    writer, release = _trusted_start_writer(automatic=True)

    task = await writer.start(
        "dev@example.apache.org",
        safe.ProjectKey("example"),
        safe.VersionKey("1.0"),
        72,
        "[VOTE] Release example 1.0",
        "Please vote.",
        "Bob",
        permitted_recipients=["dev@example.apache.org"],
        download_path_suffix=safe.RelPath("example-1.0"),
    )

    assert task.task_args["automatic_resolve_when_finished"] is True
    assert task.task_args["automatic_publish_when_resolved"] is True
    assert task.task_args["automatic_publish_asf_uid"] == "bob"
    assert args.Initiate.model_validate(task.task_args).revision_number == safe.RevisionNumber("00001")
    assert release.download_path_suffix == "example-1.0"


@pytest.mark.parametrize(
    ("flags", "status"),
    [
        ({"automatic_resolve_when_finished": True}, 403),
        ({"automatic_publish_when_resolved": True}, 403),
        ({"expected_automatic_vote_resolution": True}, 409),
    ],
)
async def test_start_refuses_automation_without_automatic_resolution(flags: dict[str, bool], status: int) -> None:
    writer, _release = _trusted_start_writer(automatic=False)

    with pytest.raises(storage.AccessError) as exc_info:
        await writer.start(
            "dev@example.apache.org",
            safe.ProjectKey("example"),
            safe.VersionKey("1.0"),
            72,
            "[VOTE] Release example 1.0",
            "Please vote.",
            "Bob",
            permitted_recipients=["dev@example.apache.org"],
            **flags,
        )

    assert exc_info.value.status == status


async def test_start_without_automatic_resolution_always_sends_the_end_reminder() -> None:
    writer, _release = _trusted_start_writer(automatic=False)

    task = await writer.start(
        "dev@example.apache.org",
        safe.ProjectKey("example"),
        safe.VersionKey("1.0"),
        72,
        "[VOTE] Release example 1.0",
        "Please vote.",
        "Bob",
        permitted_recipients=["dev@example.apache.org"],
        expected_automatic_vote_resolution=False,
    )

    assert task.task_args["notify_when_finished"] is True
    assert task.task_args["automatic_resolve_when_finished"] is False
    assert task.task_args["automatic_publish_when_resolved"] is False


def test_start_voting_form_publish_on() -> None:
    parsed = voting_shared.StartVotingForm.model_validate(
        {
            "csrf_token": "token",
            "email_to": "dev@example.apache.org",
            "vote_duration": 72,
            "subject": "[VOTE] Release example 1.0",
            "subject_template_hash": "abc",
            "body": "Please vote.",
            "automatic_publish_when_resolved": "on",
            "download_path_suffix": "example-1.0",
            "vote_mode": "trusted",
            "vote_resolution": "automatic",
            "rendered_revision": "00001",
        }
    )

    assert parsed.automatic_publish_when_resolved is True
    assert str(parsed.download_path_suffix) == "example-1.0"


def _trusted_start_writer(automatic: bool) -> tuple[vote_writer.ReleaseManager, SimpleNamespace]:
    data = mock.MagicMock()
    data.begin_immediate = mock.AsyncMock()
    data.commit = mock.AsyncMock()
    data.rollback = mock.AsyncMock()
    committee = SimpleNamespace(
        key="example",
        list_domain="example.apache.org",
        is_podling=False,
        committee_members=["alice"],
        effective_automatic_vote_resolution=automatic,
    )
    release = SimpleNamespace(
        key="example-1.0",
        project_key="example",
        project=SimpleNamespace(status=sql.ProjectStatus.ACTIVE, is_active=True),
        committee=committee,
        expedited=False,
        podling_thread_id=None,
    )
    data.release = mock.MagicMock(return_value=SimpleNamespace(demand=mock.AsyncMock(return_value=release)))
    data.project = mock.MagicMock(
        return_value=SimpleNamespace(get=mock.AsyncMock(return_value=SimpleNamespace(committee=committee)))
    )
    release_writer = SimpleNamespace(
        start_vote_no_commit=mock.AsyncMock(
            return_value=(release, 1, sql.VoteMode.TRUSTED, safe.RevisionNumber("00001"))
        ),
    )
    write_as = SimpleNamespace(
        release=release_writer,
        append_to_audit_log=mock.MagicMock(),
        distributions=SimpleNamespace(staging_repositories_ensure_unchanged=mock.AsyncMock()),
    )
    writer = object.__new__(vote_writer.ReleaseManager)
    writer._ReleaseManager__data = data
    writer._ReleaseManager__write = SimpleNamespace(authorisation=SimpleNamespace(is_member_of=lambda _key: False))
    writer._ReleaseManager__write_as = write_as
    writer._ReleaseManager__asf_uid = "bob"
    return writer, release
