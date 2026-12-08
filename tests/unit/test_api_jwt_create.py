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

import inspect
import unittest.mock as mock
from types import SimpleNamespace

import jwt
import pytest
import quart

import atr.api as api
import atr.jwtoken as jwtoken
import atr.storage as storage


def test_issue_reports_the_exp_claim_as_expires(monkeypatch) -> None:
    monkeypatch.setattr(jwtoken, "_signing_key", lambda: "a" * 64)

    token = jwtoken.issue("alice")

    claims = jwt.decode(token.jwt, options={"verify_signature": False})
    assert token.expires == claims["exp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("system", [False, True])
async def test_jwt_create_returns_the_expiry_of_the_jwt(monkeypatch, system: bool) -> None:
    token = jwtoken.IssuedToken(jwt="token", expires=99)
    issue_jwt = mock.AsyncMock(return_value=token)
    issue_system_jwt = mock.AsyncMock(return_value=token)
    writer = mock.MagicMock()
    writer.as_foundation_committer.return_value.tokens.issue_jwt = issue_jwt
    write = mock.MagicMock()
    write.return_value.__aenter__.return_value = writer
    write_as_system = mock.MagicMock()
    write_as_system.return_value.__aenter__.return_value = mock.MagicMock(tokens_issue_system_jwt=issue_system_jwt)
    monkeypatch.setattr(storage, "pat_is_system", mock.AsyncMock(return_value=system))
    monkeypatch.setattr(storage, "write", write)
    monkeypatch.setattr(storage, "write_as_system", write_as_system)

    async with quart.Quart(__name__).test_request_context("/"):
        response, status = await inspect.unwrap(api.jwt_create)(
            "jwt/create", SimpleNamespace(asfuid="alice", pat="submitted-pat")
        )

    assert status == 200
    assert response == {"endpoint": "/jwt/create", "asfuid": "alice", "jwt": "token", "expires": 99}
    assert issue_system_jwt.await_count == (1 if system else 0)
    assert issue_jwt.await_count == (0 if system else 1)
