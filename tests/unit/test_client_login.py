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
import jwt
import pydantic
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
import atr.models.api as models_api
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
_LABEL = "atr client login 2026-12-29 20:30 UTC"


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
            "client/login", SimpleNamespace(code="one-time-code", verifier=_VERIFIER, replaces="old-pat")
        )

    assert status == 200
    # The code is redeemed with nobody signed in, and the PAT is then stored as the user who approved
    assert [call.args for call in write.call_args_list] == [(None,), ("alice",)]
    redeem.assert_awaited_once_with("one-time-code", _VERIFIER)
    pat, created, expires, label, client_ip, replaces = issue.await_args.args
    assert replaces == "old-pat"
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
            await inspect.unwrap(api.client_login)(
                "client/login", SimpleNamespace(code="wrong", verifier=_VERIFIER, replaces=None)
            )

    assert exc_info.value.status == 401
    issue.assert_not_awaited()


@pytest.mark.parametrize(
    "changes",
    [
        {"code": "short"},
        {"code": "c" * 44},
        {"code": "c" * 42 + "!"},
        {"verifier": "v" * 42},
        {"verifier": "v" * 129},
        {"verifier": "v" * 63 + " "},
        {"verifier": "v" * 63 + "é"},
        {"replaces": "p" * 257},
        {"unknown": "field"},
    ],
)
def test_api_client_login_refuses_malformed_arguments(changes) -> None:
    arguments = {"code": "c" * 43, "verifier": _VERIFIER}
    parsed = models_api.ClientLoginArgs.model_validate(arguments)
    assert (parsed.code, parsed.verifier, parsed.replaces) == ("c" * 43, _VERIFIER, None)
    # Every character that RFC 7636 allows in a verifier, at its longest
    models_api.ClientLoginArgs.model_validate(arguments | {"verifier": "aZ09-._~" * 16, "replaces": "old-pat"})
    with pytest.raises(pydantic.ValidationError):
        models_api.ClientLoginArgs.model_validate(arguments | changes)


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
        f"{_QUERY}&uid=Not%20A%20UID",
    ],
)
async def test_approval_page_refuses_a_malformed_link(client_login_routes, query) -> None:
    app, approve, render = client_login_routes
    response = await app.test_client().get(f"/tokens/client?{query}")
    assert response.status_code == 400
    render.assert_not_awaited()
    approve.assert_not_awaited()


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_approval_is_refused_for_another_account_than_the_client_expects(client_login_routes, method) -> None:
    app, approve, render = client_login_routes
    if method == "GET":
        response = await app.test_client().get(f"/tokens/client?{_QUERY}&uid=bob")
    else:
        form_data = {"port": "49152", "state": _STATE, "challenge": _CHALLENGE, "uid": "bob", "csrf_token": "x"}
        response = await app.test_client().post("/tokens/client", form=form_data, headers={"Accept": "text/html"})
    assert response.status_code == 403
    body = await response.get_data(as_text=True)
    if method == "GET":
        assert "asked to sign in as bob" in body
        assert "signed in to ATR as alice" in body
    else:
        # The form names the account that the page was shown to, and the browser is now another's
        assert "offered to bob" in body
        assert "now signed in to ATR as alice" in body
    render.assert_not_awaited()
    approve.assert_not_awaited()


async def test_approval_page_is_refused_while_browsing_as_a_user(client_login_routes, monkeypatch) -> None:
    app, approve, render = client_login_routes
    session = sql.UserSession(uid="alice", admin_uid="admin")
    monkeypatch.setattr(common, "authenticate", mock.AsyncMock(return_value=web.Committer(session)))
    response = await app.test_client().get(f"/tokens/client?{_QUERY}")
    assert response.status_code == 403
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
    # The client named no account, and the form still carries the one that the page names
    for name, value in (("port", "49152"), ("state", _STATE), ("challenge", _CHALLENGE), ("uid", "alice")):
        assert f'name="{name}"' in content
        assert f'value="{value}"' in content
    # The address that the browser goes to next is a credential, and the page says so
    assert "<code>http://127.0.0.1:49152/</code>" in content
    assert "do not share it" in content
    approve.assert_not_awaited()

    # The account that the client expects is accepted when it is the one signed in
    response = await app.test_client().get(f"/tokens/client?{_QUERY}&uid=alice")
    assert response.status_code == 200
    assert 'value="alice"' in str(render.call_args.kwargs["content"])


async def test_approving_sends_the_browser_to_the_loopback_port_with_the_code(client_login_routes) -> None:
    app, approve, render = client_login_routes
    form_data = {"port": "49152", "state": _STATE, "challenge": _CHALLENGE, "uid": "alice", "csrf_token": "x"}
    response = await app.test_client().post("/tokens/client", form=form_data, headers={"Accept": "text/html"})
    assert response.status_code == 200
    approve.assert_awaited_once_with(_CHALLENGE)
    expected = f"http://127.0.0.1:49152/callback?code=one-time-code&state={_STATE}"
    assert response.headers["Refresh"] == f"0; url={expected}"
    assert response.headers["Cache-Control"] == "no-store"
    # Not a redirect, which form-action 'self' in the Content Security Policy would stop
    assert "Location" not in response.headers
    content = str(render.call_args.kwargs["content"])
    assert expected.replace("&", "&amp;") in content
    assert "Do not share it" in content


@pytest.mark.parametrize(
    "changes",
    [
        {"port": "443"},
        {"state": "short"},
        {"challenge": "not-a-challenge"},
        {"port": "49152@example.org"},
        {"uid": ""},
        {"uid": "Not A UID"},
    ],
)
async def test_approving_refuses_a_malformed_form(client_login_routes, changes) -> None:
    app, approve, _ = client_login_routes
    form_data = {"port": "49152", "state": _STATE, "challenge": _CHALLENGE, "uid": "alice", "csrf_token": "x"} | changes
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


async def test_code_is_refused_the_second_time(sqlite_sessionmaker) -> None:
    # Each step has a session of its own, as each request does, and the first is rolled back when
    # it is done. What the exchange did not commit is then gone, and the code would work again
    async with sqlite_sessionmaker() as data:
        code = await _approve(data, "alice")
        await data.rollback()

    async with sqlite_sessionmaker() as data:
        assert await _redeemer(data).client_login_redeem(code, _VERIFIER) == "alice"
        await data.rollback()

    async with sqlite_sessionmaker() as data:
        assert await data.client_login().all() == []
        with pytest.raises(storage.AccessError) as exc_info:
            await _redeemer(data).client_login_redeem(code, _VERIFIER)
        assert exc_info.value.status == 401


async def test_code_is_stored_as_a_hash(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        code = await _approve(data, "alice")
        rows = await data.client_login(asf_uid="alice", challenge=_CHALLENGE).all()
        assert [row.code_hash for row in rows] == [tokens.hash_client_login_code(code)]
        assert code not in rows[0].code_hash
        assert 0 < rows[0].expires - rows[0].created <= tokens.CLIENT_LOGIN_CODE_TTL
        assert await data.client_login(code_hash=rows[0].code_hash, created=rows[0].created).all() == rows
        assert await data.client_login(expires=rows[0].expires + 1).all() == []


async def test_code_is_used_up_by_a_wrong_verifier(sqlite_sessionmaker) -> None:
    async with sqlite_sessionmaker() as data:
        code = await _approve(data, "alice")
        await data.rollback()

    async with sqlite_sessionmaker() as data:
        with pytest.raises(storage.AccessError):
            await _redeemer(data).client_login_redeem(code, "w" * 64)
        await data.rollback()

    # The right verifier is too late: the code had its one attempt, and that was committed
    async with sqlite_sessionmaker() as data:
        assert await data.client_login().all() == []
        with pytest.raises(storage.AccessError):
            await _redeemer(data).client_login_redeem(code, _VERIFIER)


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


async def test_issue_discards_the_pat_when_the_jwt_cannot_be_issued(sqlite_sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(ldap, "is_active", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(jwtoken, "issue", mock.Mock(side_effect=RuntimeError("no signing key")))
    async with sqlite_sessionmaker() as data:
        with pytest.raises(RuntimeError, match="no signing key"):
            await _issuer(data, "alice").client_login_issue("pat-text", *_pat_times(), _LABEL, None)
        assert await data.personal_access_token().all() == []


async def test_issue_discards_the_pat_when_the_notice_cannot_be_sent(sqlite_sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(ldap, "is_active", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(jwtoken, "_signing_key", lambda: "a" * 64)
    async with sqlite_sessionmaker() as data:
        writer = _issuer(data, "alice")
        writer._FoundationCommitter__write_as.mail.send = mock.AsyncMock(side_effect=RuntimeError("no mail"))
        with pytest.raises(RuntimeError, match="no mail"):
            await writer.client_login_issue("pat-text", *_pat_times(), _LABEL, None)
        assert await data.personal_access_token().all() == []


async def test_issue_refuses_an_inactive_account_and_stores_nothing(sqlite_sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(ldap, "is_active", mock.AsyncMock(return_value=False))
    async with sqlite_sessionmaker() as data:
        writer = _issuer(data, "alice")
        with pytest.raises(storage.AccessError) as exc_info:
            await writer.client_login_issue("pat-text", *_pat_times(), _LABEL, None)
        assert exc_info.value.status == 401
        assert await data.personal_access_token().all() == []
        writer._FoundationCommitter__write_as.mail.send.assert_not_awaited()


async def test_issue_replaces_only_the_pat_of_an_earlier_client_sign_in(sqlite_sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(ldap, "is_active", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(jwtoken, "_signing_key", lambda: "a" * 64)
    created, expires = _pat_times()
    async with sqlite_sessionmaker() as data:
        for owner, text, label in (
            ("alice", "alice-earlier", f"{tokens.CLIENT_LOGIN_PAT_LABEL} 2026-01-01 00:00 UTC"),
            ("alice", "alice-manual", "made on the tokens page"),
            ("bob", "bob-earlier", f"{tokens.CLIENT_LOGIN_PAT_LABEL} 2026-01-01 00:00 UTC"),
        ):
            data.add(
                sql.PersonalAccessToken(
                    asfuid=owner, created_by=owner, token_hash=tokens.hash_pat(text), expires=expires, label=label
                )
            )
        await data.commit()

        async def remaining() -> set[str]:
            return {pat.token_hash for pat in await data.personal_access_token().all()}

        def hashes(*texts: str) -> set[str]:
            return {tokens.hash_pat(text) for text in texts}

        # A PAT that the user made themselves, somebody else's, and one that ATR does not know
        for number, replaces in enumerate(("alice-manual", "bob-earlier", "unknown")):
            await _issuer(data, "alice").client_login_issue(f"new-{number}", created, expires, _LABEL, None, replaces)
        assert await remaining() == hashes("alice-earlier", "alice-manual", "bob-earlier", "new-0", "new-1", "new-2")

        token = await _issuer(data, "alice").client_login_issue(
            "new-3", created, expires, _LABEL, None, "alice-earlier"
        )
        assert jwt.decode(token.jwt, options={"verify_signature": False})["atr_th"] == tokens.hash_pat("new-3")
        assert await remaining() == hashes("alice-manual", "bob-earlier", "new-0", "new-1", "new-2", "new-3")

        # The PAT of the sign in before this one is itself a client sign in PAT, and goes in its turn
        await _issuer(data, "alice").client_login_issue("new-4", created, expires, _LABEL, None, "new-3")
        assert await remaining() == hashes("alice-manual", "bob-earlier", "new-0", "new-1", "new-2", "new-4")


async def test_issue_stores_a_pat_and_issues_a_jwt_from_it(sqlite_sessionmaker, monkeypatch) -> None:
    monkeypatch.setattr(ldap, "is_active", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(jwtoken, "_signing_key", lambda: "a" * 64)
    created, expires = _pat_times()
    async with sqlite_sessionmaker() as data:
        writer = _issuer(data, "alice")
        token = await writer.client_login_issue("pat-text", created, expires, _LABEL, "192.0.2.1")
        pats = await data.personal_access_token().all()
        assert [(pat.asfuid, pat.token_hash, pat.label) for pat in pats] == [
            ("alice", tokens.hash_pat("pat-text"), _LABEL)
        ]
        assert pats[0].last_used is not None
        claims = jwt.decode(token.jwt, options={"verify_signature": False})
        assert (claims["sub"], claims["atr_th"]) == ("alice", tokens.hash_pat("pat-text"))
        # The user is told that a PAT was made for their account
        writer._FoundationCommitter__write_as.mail.send.assert_awaited_once()


def test_label_of_a_client_sign_in_pat_is_the_one_that_replacement_looks_for() -> None:
    label = shared.tokens.client_login_pat_label(datetime.datetime(2026, 12, 29, 20, 30, tzinfo=datetime.UTC))
    assert label == "atr client login 2026-12-29 20:30 UTC"
    assert label.startswith(tokens.CLIENT_LOGIN_PAT_LABEL)
    assert len(label) <= 100


async def test_only_one_of_two_concurrent_exchanges_gets_the_code(sqlite_sessionmaker, monkeypatch) -> None:
    # Two requests arrive with the same code and the right verifier, and both find the row before
    # either has deleted it. The second to delete finds that there is nothing left to delete
    failures: list[str] = []
    monkeypatch.setattr(tokens.log, "auth_failure", lambda _type, reason, *_args: failures.append(reason))
    async with sqlite_sessionmaker() as first_data, sqlite_sessionmaker() as second_data:
        code = await _approve(first_data, "alice")
        execute = first_data.execute
        raced: list[str] = []

        async def execute_after_the_other_request(statement, *args, **kwargs):
            if not raced:
                raced.append(await _redeemer(second_data).client_login_redeem(code, _VERIFIER))
            return await execute(statement, *args, **kwargs)

        # The row is found through the query builder, and only the delete goes through execute
        lookup = first_data.client_login(code_hash=tokens.hash_client_login_code(code))
        found = await lookup.get()
        monkeypatch.setattr(
            first_data, "client_login", lambda **_kwargs: mock.Mock(get=mock.AsyncMock(return_value=found))
        )
        monkeypatch.setattr(first_data, "execute", execute_after_the_other_request)
        with pytest.raises(storage.AccessError) as exc_info:
            await _redeemer(first_data).client_login_redeem(code, _VERIFIER)

    assert exc_info.value.status == 401
    assert raced == ["alice"]
    assert failures == ["code_already_used"]


async def test_pending_sign_ins_end_when_tokens_are_revoked(sqlite_sessionmaker) -> None:
    expires = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=1)
    async with sqlite_sessionmaker() as data:

        async def pending() -> list[str]:
            return sorted(row.asf_uid for row in await data.client_login().all())

        async def approve_all() -> None:
            await data.execute(sqlmodel.delete(sql.ClientLogin))
            for asf_uid in ("alice", "bob"):
                await _approve(data, asf_uid)

        # The user revokes one of their own PATs
        data.add(sql.PersonalAccessToken(asfuid="alice", created_by="alice", token_hash="a", expires=expires))
        await data.commit()
        await approve_all()
        token_id = (await data.personal_access_token().all())[0].id
        await _issuer(data, "alice").delete_token(token_id)
        assert await pending() == ["bob"]

        # An administrator revokes the PATs of a user, who has none at the moment
        admin = object.__new__(tokens.FoundationAdmin)
        admin._FoundationAdmin__data = data
        admin._FoundationAdmin__asf_uid = "admin"
        admin._FoundationAdmin__write_as = mock.MagicMock()
        admin._FoundationAdmin__write_as.mail.send = mock.AsyncMock()
        await approve_all()
        assert await admin.revoke_all_user_tokens("alice") == 0
        assert await pending() == ["bob"]

        # An administrator revokes the PATs of all users
        await approve_all()
        await admin.revoke_all_users_tokens()
        assert await pending() == []


@pytest.mark.parametrize(
    ("authorisation", "session"),
    [
        (True, None),
        (True, sql.UserSession(uid="bob")),
        (True, sql.UserSession(uid="alice", admin_uid="admin")),
        (False, sql.UserSession(uid="alice")),
    ],
    ids=["no session", "another user", "browsing as the user", "not a web session"],
)
async def test_sign_in_can_only_be_approved_from_the_users_own_session(
    sqlite_sessionmaker, authorisation, session
) -> None:
    async with sqlite_sessionmaker() as data:
        with pytest.raises(storage.AccessError) as exc_info:
            await _approve(data, "alice", session=session, is_asfquart_session=authorisation)
        assert exc_info.value.status == 403
        assert await data.client_login().all() == []


async def _approve(data: db.Session, asf_uid: str, session: object = ..., is_asfquart_session: bool = True) -> str:
    writer = _issuer(data, asf_uid)
    writer._FoundationCommitter__write = mock.MagicMock()
    writer._FoundationCommitter__write.authorisation.is_asfquart_session = is_asfquart_session
    if session is ...:
        session = sql.UserSession(uid=asf_uid)
    with mock.patch.object(tokens.sessions, "read", mock.AsyncMock(return_value=session)):
        return await writer.client_login_approve(_CHALLENGE)


def _issuer(data: db.Session, asf_uid: str) -> tokens.FoundationCommitter:
    writer = object.__new__(tokens.FoundationCommitter)
    writer._FoundationCommitter__data = data
    writer._FoundationCommitter__asf_uid = asf_uid
    writer._FoundationCommitter__write_as = mock.MagicMock()
    writer._FoundationCommitter__write_as.mail.send = mock.AsyncMock()
    return writer


def _pat_times() -> tuple[datetime.datetime, datetime.datetime]:
    created = datetime.datetime.now(datetime.UTC)
    return created, created + datetime.timedelta(days=180)


def _redeemer(data: db.Session) -> tokens.GeneralPublic:
    writer = object.__new__(tokens.GeneralPublic)
    writer._GeneralPublic__data = data
    return writer
