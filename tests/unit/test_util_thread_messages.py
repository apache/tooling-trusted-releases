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

import datetime
import json

import pytest

import atr.util as util


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, content_type=None):
        return self._payload

    def raise_for_status(self) -> None:
        return None


class FakeSession:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, _url: str):
        return FakeResponse(self._payload)


class FakeSearchSession(FakeSession):
    def get(self, url: str):
        return FakeResponse(self._payload["search" if ("/stats.lua?" in url) else "thread"])


def test_thread_message_from_source_keeps_headers_of_undecodable_body() -> None:
    source = b"Subject: [RESULT] [VOTE] Example\r\nContent-Type: text/plain; charset=x-unknown\r\n\r\nPassed.\r\n"

    message = util._thread_message_from_source("mid", source)

    assert (message["subject"], message["body"]) == ("[RESULT] [VOTE] Example", "")


@pytest.mark.asyncio
async def test_thread_messages_adds_same_subject_messages_sent_in_the_period(monkeypatch: pytest.MonkeyPatch) -> None:
    subject = "[VOTE] Release Example 1.0"
    emails = [
        _archived_email("before", 99, f"Re: {subject}"),
        _archived_email("vote", 100, subject),
        _archived_email("reply", 110, f"Re: {subject}"),
        _archived_email("outside", 120, f"RE: AW:  {subject}"),
        _archived_email("other-version", 130, f"Re: {subject}.1"),
        _archived_email("other-prefix", 140, f"[CANCELLED] {subject}"),
        _archived_email("last", 200, f"Re: {subject}"),
        _archived_email("after", 201, f"Re: {subject}"),
    ]

    async def _fake_get_urls_as_completed(urls):
        for email in emails:
            url = f"https://lists.apache.org/api/email.json?id={email['mid']}"
            if url in urls:
                yield url, 200, json.dumps({"id": email["mid"], "epoch": email["epoch"]}).encode()

    payload = {"thread": {"thread": emails[1] | {"children": [emails[2]]}}, "search": {"emails": emails}}
    monkeypatch.setattr(util, "create_secure_session", lambda timeout=None, ipv4_only=False: FakeSearchSession(payload))
    monkeypatch.setattr(util, "get_urls_as_completed", _fake_get_urls_as_completed)
    period_end = datetime.datetime.fromtimestamp(200, datetime.UTC)

    messages = [message async for _mid, message in util.thread_messages("threadid", strict=True, period_end=period_end)]

    assert [(message["id"], message.get("outside_thread", False)) for message in messages] == [
        ("vote", False),
        ("reply", False),
        ("outside", True),
        ("last", True),
    ]


@pytest.mark.asyncio
async def test_thread_messages_raises_when_the_search_misses_the_vote_email(monkeypatch: pytest.MonkeyPatch) -> None:
    vote_email = _archived_email("vote", 100, "[VOTE] Release Example 1.0")
    payload = {"thread": {"thread": vote_email}, "search": {"emails": []}}
    monkeypatch.setattr(util, "create_secure_session", lambda timeout=None, ipv4_only=False: FakeSearchSession(payload))
    period_end = datetime.datetime.fromtimestamp(200, datetime.UTC)

    with pytest.raises(util.FetchError, match="did not find the vote email"):
        _messages = [message async for message in util.thread_messages("threadid", strict=True, period_end=period_end)]


@pytest.mark.asyncio
async def test_thread_messages_raises_on_partial_email_fetch_when_strict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_get_urls_as_completed(_urls):
        yield "https://lists.apache.org/api/email.json?id=missing", 500, b""

    monkeypatch.setattr(
        util,
        "create_secure_session",
        lambda timeout=None, ipv4_only=False: FakeSession({"emails": [{"id": "missing"}]}),
    )
    monkeypatch.setattr(util, "get_urls_as_completed", _fake_get_urls_as_completed)

    with pytest.raises(util.FetchError, match="Failed to fetch email data"):
        _messages = [message async for message in util.thread_messages("threadid", strict=True)]


@pytest.mark.asyncio
async def test_thread_messages_raises_on_partial_email_parse_when_strict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_get_urls_as_completed(_urls):
        yield "https://lists.apache.org/api/email.json?id=broken", 200, b"{not json"

    monkeypatch.setattr(
        util,
        "create_secure_session",
        lambda timeout=None, ipv4_only=False: FakeSession({"emails": [{"id": "broken"}]}),
    )
    monkeypatch.setattr(util, "get_urls_as_completed", _fake_get_urls_as_completed)

    with pytest.raises(util.FetchError, match="Failed to parse email JSON"):
        _messages = [message async for message in util.thread_messages("threadid", strict=True)]


@pytest.mark.asyncio
async def test_thread_messages_raises_on_unmatched_source_url_when_strict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_get_urls_as_completed(_urls):
        yield (
            "https://lists.apache.org/api/source.lua?id=ok&format=raw",
            200,
            b"From: <example.voter9@apache.org>\r\n\r\n+1\r\n",
        )

    monkeypatch.setattr(
        util,
        "create_secure_session",
        lambda timeout=None, ipv4_only=False: FakeSession({"emails": [{"id": "ok"}]}),
    )
    monkeypatch.setattr(util, "get_urls_as_completed", _fake_get_urls_as_completed)

    with pytest.raises(util.FetchError, match="Failed to fetch email source"):
        _messages = [message async for message in util.thread_messages("threadid", strict=True, source=True)]


@pytest.mark.asyncio
async def test_thread_messages_skips_partial_email_fetches_when_not_strict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_get_urls_as_completed(_urls):
        yield "https://lists.apache.org/api/email.json?id=missing", 500, b""
        yield "https://lists.apache.org/api/email.json?id=ok", 200, json.dumps({"id": "ok", "epoch": 1}).encode()

    monkeypatch.setattr(
        util,
        "create_secure_session",
        lambda timeout=None, ipv4_only=False: FakeSession({"emails": [{"id": "missing"}, {"id": "ok"}]}),
    )
    monkeypatch.setattr(util, "get_urls_as_completed", _fake_get_urls_as_completed)

    messages = [message async for message in util.thread_messages("threadid", strict=False)]

    assert messages == [("ok", {"id": "ok", "epoch": 1})]


@pytest.mark.asyncio
async def test_thread_messages_skips_unparseable_source_when_strict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_get_urls_as_completed(_urls):
        yield "https://lists.apache.org/api/source.lua?id=broken", 200, b'From: @, :> <,"@,[\r\n\r\n+1\r\n'
        yield "https://lists.apache.org/api/source.lua?id=ok", 200, b"From: <example.voter9@apache.org>\r\n\r\n+1\r\n"

    monkeypatch.setattr(
        util,
        "create_secure_session",
        lambda timeout=None, ipv4_only=False: FakeSession({"emails": [{"id": "broken"}, {"id": "ok"}]}),
    )
    monkeypatch.setattr(util, "get_urls_as_completed", _fake_get_urls_as_completed)

    messages = [message async for message in util.thread_messages("threadid", strict=True, source=True)]

    assert [mid for mid, _message in messages] == ["ok"]


def _archived_email(mid: str, epoch: int, subject: str) -> dict[str, object]:
    return {"id": mid, "mid": mid, "epoch": epoch, "subject": subject, "list_raw": "<dev.example.apache.org>"}
