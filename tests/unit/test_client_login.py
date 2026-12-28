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

import base64
import contextlib
import datetime
import hashlib
import inspect
import time
import unittest.mock as mock
import urllib.parse
from collections.abc import AsyncIterator
from types import SimpleNamespace

import asfquart.session
import pytest
import quart
import quart_rate_limiter as rate_limiter
import sqlalchemy
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.api as api
import atr.blueprints.api as api_blueprint
import atr.blueprints.common as common
import atr.db as db
import atr.errors as errors
import atr.get.tokens
import atr.jwtoken as jwtoken
import atr.ldap as ldap
import atr.models.sql as sql
import atr.post.tokens
import atr.sessions as sessions
import atr.shared as shared
import atr.storage as storage
import atr.storage.writers.tokens as tokens
import atr.tasks.maintenance as maintenance
import atr.web as web

_VERIFIER = "v" * 64
_CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(_VERIFIER.encode()).digest()).rstrip(b"=").decode()
_STATE = "s" * 32
_QUERY = f"port=49152&state={_STATE}&challenge={_CHALLENGE}"


@pytest.fixture
def client_login_routes(monkeypatch):
    session = sql.UserSession(uid="alice")
    monkeypatch.setattr(asfquart.session, "read", mock.AsyncMock(return_value=session))
    monkeypatch.setattr(common, "authenticate", mock.AsyncMock(return_value=web.Committer(session)))
    monkeypatch.setattr(sessions, "form_error_pop", mock.AsyncMock(return_value={}))
    monkeypatch.setattr(sessions, "form_error_put", mock.AsyncMock())
    writer = mock.MagicMock()
    approve = mock.AsyncMock(return_value="one-time-code")
    writer.as_foundation_committer.return_value.tokens.client_login_approve = approve
    monkeypatch.setattr(storage, "write", lambda _: contextlib.nullcontext(writer))
    render = mock.AsyncMock(return_value="rendered page")
    monkeypatch.setattr(atr.get.tokens.template, "blank", render)
    app = quart.Quart(__name__)
    app.secret_key = "test-key"
    app.add_url_rule("/tokens", endpoint=atr.get.tokens.tokens.endpoint, view_func=atr.get.tokens.tokens)
    app.add_url_rule("/tokens/client", endpoint=atr.get.tokens.client.endpoint, view_func=atr.get.tokens.client)
    app.add_url_rule(
        "/tokens/client",
        endpoint=atr.post.tokens.client_post.endpoint,
        view_func=atr.post.tokens.client_post,
        methods=["POST"],
    )

    @app.errorhandler(errors.ASFQuartException)
    async def refused(error: errors.ASFQuartException) -> tuple[str, int]:
        return errors.message(error), errors.response_status_code(error)

    return app, approve, render


@pytest.fixture
async def sqlite_sessionmaker() -> AsyncIterator[sqlalchemy.ext.asyncio.async_sessionmaker[db.Session]]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(sqlmodel.SQLModel.metadata.create_all)
    sessionmaker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    yield sessionmaker
    await engine.dispose()


async def test_api_client_login_exchanges_the_code_for_a_pat_and_a_jwt(monkeypatch) -> None:
    redeem = mock.AsyncMock(return_value="alice")
    issue = mock.AsyncMock(return_value=jwtoken.IssuedToken(jwt="issued-jwt", expires=99))
    writer = mock.MagicMock()
    writer.as_general_public.return_value.tokens.client_login_redeem = redeem
    writer.as_foundation_committer.return_value.tokens.client_login_issue = issue
    write = mock.MagicMock()
    write.return_value.__aenter__.return_value = writer
    monkeypatch.setattr(storage, "write", write)

    async with quart.Quart(__name__).test_request_context("/"):
        response, status = await inspect.unwrap(api.client_login)(
            "client/login", SimpleNamespace(code="one-time-code", verifier=_VERIFIER)
        )

    assert status == 200
    # The code is redeemed with nobody signed in, and the PAT is then stored as the user who approved
    assert [call.args for call in write.call_args_list] == [(None,), ("alice",)]
    redeem.assert_awaited_once_with("one-time-code", _VERIFIER)
    pat, created, expires, label, client_ip = issue.await_args.args
    assert expires - created == datetime.timedelta(days=shared.tokens.PAT_EXPIRY_DAYS)
    assert label == shared.tokens.client_login_pat_label(created)
    assert client_ip is None
    assert response == {"endpoint": "/client/login", "asfuid": "alice", "pat": pat, "jwt": "issued-jwt", "expires": 99}


async def test_api_client_login_issues_nothing_when_the_code_is_refused(monkeypatch) -> None:
    refused = storage.AccessError("The sign in code is invalid or has expired", status=401)
    writer = mock.MagicMock()
    writer.as_general_public.return_value.tokens.client_login_redeem = mock.AsyncMock(side_effect=refused)
    issue = mock.AsyncMock()
    writer.as_foundation_committer.return_value.tokens.client_login_issue = issue
    write = mock.MagicMock()
    write.return_value.__aenter__.return_value = writer
    monkeypatch.setattr(storage, "write", write)

    async with quart.Quart(__name__).test_request_context("/"):
        with pytest.raises(storage.AccessError) as exc_info:
            await inspect.unwrap(api.client_login)("client/login", SimpleNamespace(code="wrong", verifier=_VERIFIER))

    assert exc_info.value.status == 401
    issue.assert_not_awaited()


def test_api_client_login_route_has_its_own_auth_scheme_and_a_rate_limit() -> None:
    assert api_blueprint.route_auth_schemes()["client_login"] == "client_login"
    limits = getattr(api.client_login, rate_limiter.QUART_RATE_LIMITER_LIMITS_ATTRIBUTE, [])
    assert [(limit.count, limit.period) for limit in limits] == [(20, datetime.timedelta(hours=1))]


@pytest.mark.parametrize(
    "query",
    [
        "",
        f"port=80&state={_STATE}&challenge={_CHALLENGE}",
        f"port=70000&state={_STATE}&challenge={_CHALLENGE}",
        f"port=49152&state=short&challenge={_CHALLENGE}",
        f"port=49152&state={_STATE}%0d%0a&challenge={_CHALLENGE}",
        f"port=49152&state={_STATE}&challenge=tooshort",
        f"port=49152&state={_STATE}&challenge={_CHALLENGE}=",
    ],
)
async def test_approval_page_refuses_a_malformed_link(client_login_routes, query) -> None:
    app, approve, render = client_login_routes
    response = await app.test_client().get(f"/tokens/client?{query}")
    assert response.status_code == 400
    render.assert_not_awaited()
    approve.assert_not_awaited()


async def test_approval_page_shows_who_and_where_and_changes_nothing(client_login_routes) -> None:
    app, approve, render = client_login_routes
    response = await app.test_client().get(f"/tokens/client?{_QUERY}")
    assert response.status_code == 200
    content = str(render.call_args.kwargs["content"])
    assert "<strong>alice</strong>" in content
    assert "<code>49152</code>" in content
    assert 'action="/tokens/client"' in content
    for name, value in (("port", "49152"), ("state", _STATE), ("challenge", _CHALLENGE)):
        assert f'name="{name}"' in content
        assert f'value="{value}"' in content
    approve.assert_not_awaited()


async def test_approving_sends_the_browser_to_the_loopback_port_with_the_code(client_login_routes) -> None:
    app, approve, render = client_login_routes
    form_data = {"port": "49152", "state": _STATE, "challenge": _CHALLENGE, "csrf_token": "x"}
    response = await app.test_client().post("/tokens/client", form=form_data, headers={"Accept": "text/html"})
    assert response.status_code == 200
    approve.assert_awaited_once_with(_CHALLENGE)
    expected = f"http://127.0.0.1:49152/callback?code=one-time-code&state={_STATE}"
    assert response.headers["Refresh"] == f"0; url={expected}"
    assert response.headers["Cache-Control"] == "no-store"
    # Not a redirect, which form-action 'self' in the Content Security Policy would stop
    assert "Location" not in response.headers
    assert expected.replace("&", "&amp;") in str(render.call_args.kwargs["content"])


@pytest.mark.parametrize(
    "changes",
    [{"port": "443"}, {"state": "short"}, {"challenge": "not-a-challenge"}, {"port": "49152@example.org"}],
)
async def test_approving_refuses_a_malformed_form(client_login_routes, changes) -> None:
    app, approve, _ = client_login_routes
    form_data = {"port": "49152", "state": _STATE, "challenge": _CHALLENGE, "csrf_token": "x"} | changes
    response = await app.test_client().post("/tokens/client", form=form_data, headers={"Accept": "text/html"})
    assert response.status_code == 302
    assert "Refresh" not in response.headers
    approve.assert_not_awaited()


def test_approving_is_rate_limited() -> None:
    limits = getattr(atr.post.tokens.client_post, rate_limiter.QUART_RATE_LIMITER_LIMITS_ATTRIBUTE, [])
    assert [(limit.count, limit.period) for limit in limits] == [(10, datetime.timedelta(hours=1))]


def test_callback_url_only_ever_points_at_the_loopback_address() -> None:
    url = shared.tokens.client_login_callback_url(49152, "a code/with?odd&characters", _STATE)
    parts = urllib.parse.urlsplit(url)
    assert (parts.scheme, parts.hostname, parts.port, parts.path) == ("http", "127.0.0.1", 49152, "/callback")
    assert urllib.parse.parse_qs(parts.query) == {"code": ["a code/with?odd&characters"], "state": [_STATE]}
    with pytest.raises(ValueError, match="Port"):
        shared.tokens.client_login_callback_url(80, "code", _STATE)
    with pytest.raises(ValueError, match="State"):
        shared.tokens.client_login_callback_url(49152, "code", "@example.org/")


def test_challenge_is_the_pkce_s256_of_the_verifier() -> None:
    # The example in RFC 7636, appendix B
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert tokens.client_login_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert tokens.client_login_challenge(_VERIFIER) == _CHALLENGE


async def test_code_is_stored_as_a_hash_and_works_once(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        code = await _approve(data, "alice")
        rows = await data.query_all(sqlmodel.select(sql.ClientLogin))
        assert [(row.code_hash, row.asf_uid, row.challenge) for row in rows] == [
            (tokens.hash_client_login_code(code), "alice", _CHALLENGE)
        ]
        assert code not in rows[0].code_hash
        assert 0 < rows[0].expires - rows[0].created <= tokens.CLIENT_LOGIN_CODE_TTL

        assert await _redeemer(data).client_login_redeem(code, _VERIFIER) == "alice"
        assert await data.query_all(sqlmodel.select(sql.ClientLogin)) == []
        with pytest.raises(storage.AccessError) as exc_info:
            await _redeemer(data).client_login_redeem(code, _VERIFIER)
        assert exc_info.value.status == 401


async def test_code_is_used_up_by_a_wrong_verifier(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        code = await _approve(data, "alice")
        with pytest.raises(storage.AccessError):
            await _redeemer(data).client_login_redeem(code, "w" * 64)
        # The right verifier is too late: the code had its one attempt
        with pytest.raises(storage.AccessError):
            await _redeemer(data).client_login_redeem(code, _VERIFIER)
        assert await data.query_all(sqlmodel.select(sql.ClientLogin)) == []


async def test_expired_code_is_refused_and_pruned(sqlite_sessionmaker, monkeypatch) -> None:
    async with sqlite_sessionmaker() as data:
        expired = await _approve(data, "alice")
        row = (await data.query_all(sqlmodel.select(sql.ClientLogin)))[0]
        row.expires = int(time.time()) - 1
        await data.commit()
        live = await _approve(data, "bob")

        monkeypatch.setattr(db, "session", lambda: contextlib.nullcontext(data))
        await maintenance._workflow_auth_maintenance()
        assert [row.asf_uid for row in await data.query_all(sqlmodel.select(sql.ClientLogin))] == ["bob"]

        with pytest.raises(storage.AccessError):
            await _redeemer(data).client_login_redeem(expired, _VERIFIER)
        row = (await data.query_all(sqlmodel.select(sql.ClientLogin)))[0]
        row.expires = int(time.time()) - 1
        await data.commit()
        with pytest.raises(storage.AccessError):
            await _redeemer(data).client_login_redeem(live, _VERIFIER)


@pytest.mark.parametrize("active", [True, False])
async def test_issue_stores_a_pat_only_for_an_active_account(monkeypatch, active) -> None:
    monkeypatch.setattr(ldap, "is_active", mock.AsyncMock(return_value=active))
    writer = object.__new__(tokens.FoundationCommitter)
    writer._FoundationCommitter__asf_uid = "alice"
    writer.add_token = mock.AsyncMock()
    issued = jwtoken.IssuedToken(jwt="issued-jwt", expires=99)
    writer.issue_jwt = mock.AsyncMock(return_value=issued)
    created = datetime.datetime.now(datetime.UTC)
    expires = created + datetime.timedelta(days=180)

    if active:
        assert await writer.client_login_issue("pat-text", created, expires, "label", "192.0.2.1") == issued
        writer.add_token.assert_awaited_once_with(tokens.hash_pat("pat-text"), created, expires, "label")
        writer.issue_jwt.assert_awaited_once_with("pat-text", "192.0.2.1")
    else:
        with pytest.raises(storage.AccessError) as exc_info:
            await writer.client_login_issue("pat-text", created, expires, "label", "192.0.2.1")
        assert exc_info.value.status == 401
        writer.add_token.assert_not_awaited()
        writer.issue_jwt.assert_not_awaited()


async def _approve(data: db.Session, asf_uid: str) -> str:
    writer = object.__new__(tokens.FoundationCommitter)
    writer._FoundationCommitter__data = data
    writer._FoundationCommitter__asf_uid = asf_uid
    writer._FoundationCommitter__write_as = mock.MagicMock()
    return await writer.client_login_approve(_CHALLENGE)


def _redeemer(data: db.Session) -> tokens.GeneralPublic:
    writer = object.__new__(tokens.GeneralPublic)
    writer._GeneralPublic__data = data
    return writer
