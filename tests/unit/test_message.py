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

"""Tests for sender and recipient validation in atr.tasks.message module."""

import contextlib
import datetime
import unittest.mock as mock
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pydantic
import pytest

import atr.construct as construct
import atr.ldap as ldap
import atr.mail as mail
import atr.models.args as args
import atr.models.sql as sql
import atr.tasks.message as message

if TYPE_CHECKING:
    from pytest import MonkeyPatch


def test_send_args_accepts_and_rejects_message_id() -> None:
    base = _send_args()
    without_message_id = args.Send.model_validate(base)
    with_message_id = args.Send.model_validate({**base, "message_id": "preallocated@example.apache.org"})

    assert without_message_id.message_id is None
    assert with_message_id.message_id == "preallocated@example.apache.org"
    with pytest.raises(pydantic.ValidationError, match=r"Message ID"):
        args.Send.model_validate({**base, "message_id": "preallocated@example.org"})


@pytest.mark.asyncio
async def test_send_delivers_system_token_expiry_notifications(monkeypatch: MonkeyPatch) -> None:
    mock_mail_send = mock.AsyncMock(return_value=("test-mid@apache.org", []))
    system_write = mock.MagicMock(mail_send=mock_mail_send)
    monkeypatch.setattr(
        "atr.tasks.message.storage.write_as_system", lambda _service: contextlib.nullcontext(system_write)
    )
    notice = construct.system_token_expiry_notification("deploy", "admin", datetime.datetime.now(datetime.UTC), 7)

    await message.send(notice.as_task_args())

    mock_mail_send.assert_awaited_once()


@pytest.mark.parametrize(
    ("task_id", "actor", "is_admin", "overrides", "allowed"),
    [
        (1, "validuser", True, {}, True),
        (None, "validuser", True, {}, False),
        (1, None, True, {}, False),
        (1, "otheradmin", True, {}, False),
        (1, "validuser", False, {}, False),
        (1, "validuser", True, {"email_to": "other@apache.org"}, False),
        (1, "validuser", True, {"email_cc": ["other@apache.org"]}, False),
        (1, "validuser", True, {"email_bcc": []}, False),
        (1, "validuser", True, {"email_bcc": ["dev@tooling.apache.org"]}, False),
        (1, "validuser", True, {"email_bcc": ["validuser@apache.org"]}, False),
    ],
)
async def test_send_pat_notice_requires_admin_task_and_fixed_addressing(
    monkeypatch, task_id, actor, is_admin, overrides, allowed
):
    monkeypatch.setattr(message, "_verify_sender_account", mock.AsyncMock())
    monkeypatch.setattr(message.user, "is_admin_async", mock.AsyncMock(return_value=is_admin))
    data = mock.Mock()
    task = sql.Task(task_type=sql.TaskType.MESSAGE_SEND, asf_uid=actor) if actor else None
    data.task.return_value.get = mock.AsyncMock(return_value=task)
    monkeypatch.setattr(message.db, "session", lambda: contextlib.nullcontext(data))
    write = mock.Mock()
    delivery = write.as_foundation_committer.return_value.mail.send = mock.AsyncMock(return_value=("mid", []))
    monkeypatch.setattr(message.storage, "write", lambda _uid: contextlib.nullcontext(write))
    notice = (
        _send_args(email_to="validuser@apache.org")
        | {
            "pat_revocation_notice": True,
            "email_bcc": ["affected@apache.org"],
        }
        | overrides
    )
    if not allowed:
        with pytest.raises(message.SendError):
            await message.send(notice, task_id=task_id)
        delivery.assert_not_awaited()
        return
    await message.send(notice, task_id=task_id)
    delivery.assert_awaited_once()
    sent = delivery.await_args.args[0]
    assert sent.email_to == "validuser@apache.org"
    assert sent.email_bcc == ["affected@apache.org"]
    delivery.return_value = ("mid", ["failed to send to affected@apache.org: refused"])
    with pytest.raises(message.SendError, match="some recipients may have received it"):
        await message.send(notice, task_id=task_id)


@pytest.mark.asyncio
async def test_send_lets_noreply_write_only_to_the_alert_address(monkeypatch: MonkeyPatch) -> None:
    mock_mail_send = mock.AsyncMock(return_value=("test-mid@apache.org", []))

    @contextlib.asynccontextmanager
    async def mock_write_as_system(_service: object) -> AsyncIterator[mock.MagicMock]:
        yield mock.MagicMock(mail_send=mock_mail_send)

    monkeypatch.setattr("atr.tasks.message.storage.write_as_system", mock_write_as_system)

    result = await message.send(
        _send_args(email_sender=mail.NOREPLY_EMAIL_ADDRESS, email_to=mail.INFRASTRUCTURE_ALERT_ADDRESS)
    )

    assert result is not None
    mock_mail_send.assert_awaited_once()
    with pytest.raises(message.SendError, match="You are not permitted to send emails"):
        await message.send(_send_args(email_sender=mail.NOREPLY_EMAIL_ADDRESS, email_to="validuser@apache.org"))


@pytest.mark.asyncio
async def test_send_passes_message_id_to_mail_writer(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        "atr.tasks.message.ldap.account_lookup",
        mock.AsyncMock(
            return_value=ldap.Result(
                dn="uid=validuser,ou=people,dc=apache,dc=org", uid=["validuser"], cn=["Valid User"]
            )
        ),
    )
    mock_mail_send = mock.AsyncMock(return_value=("preallocated@example.apache.org", []))
    mock_wafc = mock.MagicMock()
    mock_wafc.mail.send = mock_mail_send
    mock_write = mock.MagicMock()
    mock_write.as_foundation_committer.return_value = mock_wafc

    @contextlib.asynccontextmanager
    async def mock_storage_write(_asf_uid: str) -> AsyncIterator[mock.MagicMock]:
        yield mock_write

    monkeypatch.setattr("atr.tasks.message.storage.write", mock_storage_write)

    result = await message.send(
        _send_args(email_sender="validuser@apache.org", message_id="preallocated@example.apache.org")
    )
    sent_message = mock_mail_send.call_args.args[0]

    assert result is not None
    assert result.mid == "preallocated@example.apache.org"
    assert sent_message.message_id == "preallocated@example.apache.org"


@pytest.mark.asyncio
async def test_send_raises_when_all_recipients_fail(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        "atr.tasks.message.ldap.account_lookup",
        mock.AsyncMock(
            return_value=ldap.Result(
                dn="uid=validuser,ou=people,dc=apache,dc=org", uid=["validuser"], cn=["Valid User"]
            )
        ),
    )
    mock_mail_send = mock.AsyncMock(
        return_value=("mid@apache.org", ["failed to send to dev@project.apache.org: connection refused"])
    )
    mock_wafc = mock.MagicMock()
    mock_wafc.mail.send = mock_mail_send
    mock_write = mock.MagicMock()
    mock_write.as_foundation_committer.return_value = mock_wafc

    @contextlib.asynccontextmanager
    async def mock_storage_write(_asf_uid: str) -> AsyncIterator[mock.MagicMock]:
        yield mock_write

    monkeypatch.setattr("atr.tasks.message.storage.write", mock_storage_write)

    with pytest.raises(message.SendError, match=r"any recipient"):
        await message.send(_send_args(email_sender="validuser@apache.org"))


@pytest.mark.asyncio
async def test_send_rejects_banned_asf_account(monkeypatch: MonkeyPatch) -> None:
    """Test that a banned ASF account raises SendError."""
    monkeypatch.setattr(
        "atr.tasks.message.ldap.account_lookup",
        mock.AsyncMock(
            return_value=ldap.Result(
                dn="uid=banneduser,ou=people,dc=apache,dc=org",
                uid=["banneduser"],
                cn=["Banned User"],
                asf_banned=["yes"],
            )
        ),
    )

    with pytest.raises(message.SendError, match=r"banned"):
        await message.send(_send_args(email_sender="banneduser@apache.org"))


@pytest.mark.asyncio
async def test_send_rejects_bare_invalid_asf_id(monkeypatch: MonkeyPatch) -> None:
    """Test that a bare ASF UID (no @) not found in LDAP raises SendError."""
    monkeypatch.setattr("atr.tasks.message.ldap.account_lookup", mock.AsyncMock(return_value=None))

    with pytest.raises(pydantic.ValidationError, match=r"not a valid email address"):
        await message.send(_send_args(email_sender="nosuchuser"))


@pytest.mark.asyncio
async def test_send_rejects_invalid_asf_id(monkeypatch: MonkeyPatch) -> None:
    """Test that an ASF UID not found in LDAP raises SendError."""
    # ldap.account_lookup returns None for an unknown UID
    monkeypatch.setattr("atr.tasks.message.ldap.account_lookup", mock.AsyncMock(return_value=None))

    with pytest.raises(message.SendError, match=r"Invalid email account"):
        await message.send(_send_args(email_sender="nosuchuser@apache.org"))


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient_field", ["email_to", "email_cc", "email_bcc"])
@pytest.mark.parametrize("recipient", ["otheruser@apache.org", "announce@example.org", "announce@notapache.org"])
async def test_send_rejects_unauthorized_recipients(
    monkeypatch: MonkeyPatch, recipient_field: str, recipient: str
) -> None:
    monkeypatch.setattr(
        "atr.tasks.message.ldap.account_lookup",
        mock.AsyncMock(
            return_value=ldap.Result(
                dn="uid=validuser,ou=people,dc=apache,dc=org", uid=["validuser"], cn=["Valid User"]
            )
        ),
    )
    mock_storage_write = mock.MagicMock()
    monkeypatch.setattr("atr.tasks.message.storage.write", mock_storage_write)
    task_args = _send_args()
    task_args[recipient_field] = recipient if (recipient_field == "email_to") else [recipient]

    with pytest.raises(message.SendError, match="You are not permitted to send emails"):
        await message.send(task_args)

    mock_storage_write.assert_not_called()


@pytest.mark.asyncio
async def test_send_returns_warnings_on_partial_failure(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        "atr.tasks.message.ldap.account_lookup",
        mock.AsyncMock(
            return_value=ldap.Result(
                dn="uid=validuser,ou=people,dc=apache,dc=org", uid=["validuser"], cn=["Valid User"]
            )
        ),
    )
    mock_mail_send = mock.AsyncMock(
        return_value=("mid@apache.org", ["failed to send to other@project.apache.org: connection refused"])
    )
    mock_wafc = mock.MagicMock()
    mock_wafc.mail.send = mock_mail_send
    mock_write = mock.MagicMock()
    mock_write.as_foundation_committer.return_value = mock_wafc

    @contextlib.asynccontextmanager
    async def mock_storage_write(_asf_uid: str) -> AsyncIterator[mock.MagicMock]:
        yield mock_write

    monkeypatch.setattr("atr.tasks.message.storage.write", mock_storage_write)

    result = await message.send(
        {**_send_args(email_sender="validuser@apache.org"), "email_cc": ["other@project.apache.org"]}
    )

    assert result is not None
    assert result.mail_send_warnings == ["failed to send to other@project.apache.org: connection refused"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient_field", ["email_to", "email_cc", "email_bcc"])
@pytest.mark.parametrize("recipient", ["dev@project.apache.org", "validuser@apache.org", "announce@apache.org"])
async def test_send_succeeds_with_valid_asf_id(monkeypatch: MonkeyPatch, recipient_field: str, recipient: str) -> None:
    """A valid ASF sender can deliver to each permitted recipient in any envelope field."""
    # ldap.account_lookup returns a dict for a known UID
    monkeypatch.setattr(
        "atr.tasks.message.ldap.account_lookup",
        mock.AsyncMock(
            return_value=ldap.Result(
                dn="uid=validuser,ou=people,dc=apache,dc=org", uid=["validuser"], cn=["Valid User"]
            )
        ),
    )

    # Mock the storage.write async context manager chain:
    #   storage.write(uid) -> write -> write.as_foundation_committer() -> wafc -> wafc.mail.send() -> (mid, [])
    mock_mail_send = mock.AsyncMock(return_value=("test-mid@apache.org", []))
    mock_wafc = mock.MagicMock()
    mock_wafc.mail.send = mock_mail_send
    mock_write = mock.MagicMock()
    mock_write.as_foundation_committer.return_value = mock_wafc

    @contextlib.asynccontextmanager
    async def mock_storage_write(_asf_uid: str) -> AsyncIterator[mock.MagicMock]:
        yield mock_write

    monkeypatch.setattr("atr.tasks.message.storage.write", mock_storage_write)

    task_args = _send_args(email_to="private@project.apache.org")
    task_args[recipient_field] = recipient if (recipient_field == "email_to") else [recipient]
    result = await message.send(task_args)

    # Verify the result
    assert result is not None
    assert result.mid == "test-mid@apache.org"
    assert result.mail_send_warnings == []

    # Verify mail.send was called exactly once
    mock_mail_send.assert_awaited_once()
    sent_message = mock_mail_send.call_args.args[0]
    assert getattr(sent_message, recipient_field) == task_args[recipient_field]


def test_send_task_args_omits_only_empty_message_id() -> None:
    base = args.Send.model_validate(_send_args())
    with_message_id = args.Send.model_validate(_send_args(message_id="preallocated@example.apache.org"))

    without_message_id = base.as_task_args()
    with_supplied_message_id = with_message_id.as_task_args()

    assert "pat_revocation_notice" not in without_message_id
    assert "message_id" not in without_message_id
    assert "in_reply_to" in without_message_id
    assert without_message_id["in_reply_to"] is None
    assert with_supplied_message_id["message_id"] == "preallocated@example.apache.org"


def _send_args(
    email_sender: str = "validuser@apache.org",
    email_to: str = "dev@project.apache.org",
    subject: str = "Test Subject",
    body: str = "Test body",
    in_reply_to: str | None = None,
    message_id: str | None = None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "email_sender": email_sender,
        "email_to": email_to,
        "subject": subject,
        "body": body,
        "in_reply_to": in_reply_to,
        "footer_category": mail.MailFooterCategory.NONE,
    }
    if message_id is not None:
        result["message_id"] = message_id
    return result
