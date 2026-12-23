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
import inspect
import unittest.mock as mock

import pytest
import sqlalchemy
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.api
import atr.cache as cache
import atr.models as models
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.unsafe as unsafe
import atr.pgp as pgp
import atr.storage.datatypes as datatypes
import atr.storage.outcome as outcome
import atr.storage.writers.keys as keys
import tests.unit.pgp_fixtures as pgp_fixtures


@pytest.mark.asyncio
async def test_key_add_reports_a_multi_key_block_as_a_bad_request() -> None:
    write = mock.MagicMock()
    write.as_foundation_committer.return_value.keys.ensure_stored_one = mock.AsyncMock(
        return_value=(outcome.Error(ValueError("This block contains 2 keys; add one key at a time")), {})
    )

    @contextlib.asynccontextmanager
    async def write_context(_asf_uid):
        yield write

    args = models.api.KeyAddArgs(asfuid="alice", key="-----BEGIN PGP PUBLIC KEY BLOCK-----\n", committees=[])
    with (
        mock.patch.object(atr.api, "_jwt_asf_uid", return_value="alice"),
        mock.patch.object(atr.api.storage, "write", new=write_context),
        pytest.raises(atr.api.exceptions.BadRequest, match="contains 2 keys"),
    ):
        await inspect.unwrap(atr.api.key_add)("key/add", args)


def test_key_delete_results_carry_publication_warnings() -> None:
    warning = (
        "KEYS publication to SVN was skipped for example because automated publication is disabled."
        " Remove the key manually if necessary."
    )
    results = models.api.KeyDeleteResults(endpoint="/key/delete", success=True, warnings=[warning])

    parsed = models.api.validate_key_delete(results.model_dump(mode="json"))

    assert parsed.warnings == [warning]
    assert models.api.KeyDeleteResults(endpoint="/key/delete", success=True).warnings == []


def test_key_response_copy_does_not_dirty_the_database() -> None:
    engine = sqlmodel.create_engine("sqlite://")
    sqlmodel.SQLModel.metadata.create_all(engine)
    with sqlmodel.Session(engine, expire_on_commit=False) as data:
        stored = _certificate()
        data.add(stored)
        data.commit()
        before = stored.model_dump()

        response = atr.api._key_for_response(stored)

        assert response is not stored
        assert sqlalchemy.inspect(response).transient
        assert sqlalchemy.inspect(stored).persistent
        assert not data.dirty
        assert not data.new
        assert stored.model_dump() == before
        assert response.ascii_armored_key.splitlines()[-2] == "=mT6V"
    engine.dispose()


def test_key_response_identifies_invalid_stored_armor() -> None:
    stored = _certificate()
    stored.ascii_armored_key *= 2

    with pytest.raises(ValueError, match=stored.fingerprint):
        atr.api._key_for_response(stored)


@pytest.mark.parametrize("handler_name", ["committee_keys", "key_get", "keys_user"])
async def test_key_responses_rearmor_without_changing_stored_values(handler_name: str) -> None:
    certificates = [_certificate(), _certificate(pgp_fixtures.RFC9580_V6_PUBLIC_KEY_ASC)]
    before = [key.model_dump(mode="json") for key in certificates]
    committees = [sql.Committee(key=key, signing_certificates=certificates) for key in ("other", "example")]
    data = mock.MagicMock()
    data.signing_certificate.return_value.demand = mock.AsyncMock(return_value=certificates[0])
    data.signing_certificate.return_value.all = mock.AsyncMock(return_value=certificates)
    data.committee.return_value.demand = mock.AsyncMock(return_value=committees[1])
    args = {
        "committee_keys": ("committee/keys", safe.CommitteeKey("example")),
        "key_get": ("key/get", unsafe.UnsafeStr(certificates[0].fingerprint)),
        "keys_user": ("keys/user", unsafe.UnsafeStr("alice")),
    }

    with mock.patch.object(atr.api.db, "session", return_value=contextlib.nullcontext(data)):
        response, status = await inspect.unwrap(getattr(atr.api, handler_name))(*args[handler_name])

    assert status == 200
    parsed = models.api.ResultsAdapter.validate_python(response)
    assert parsed.model_dump(mode="json") == response
    returned = [response["key"]] if handler_name == "key_get" else response["keys"]
    expected = before[:1] if handler_name == "key_get" else before
    added = {"committee_keys": ["example", "other"]} if handler_name == "keys_user" else {}
    for original, result in zip(expected, returned, strict=True):
        described = result.pop("primary_and_subkeys", None)
        assert (described is not None) == (handler_name == "keys_user")
        rearmored = {"ascii_armored_key": pgp.certificate_rearmored(original["ascii_armored_key"])}
        assert result == original | rearmored | added
    assert returned[0]["ascii_armored_key"].splitlines()[-2] == "=mT6V"
    if len(returned) == 2:
        assert not any(line.startswith("=") for line in returned[1]["ascii_armored_key"].splitlines())
    assert [key.model_dump(mode="json") for key in certificates] == before


async def test_keys_upload_returns_compatible_success_and_error_keys() -> None:
    write = mock.MagicMock()
    write.authorisation.asf_uid = "alice"
    writer = keys.CommitteeMember(write, mock.MagicMock(), mock.MagicMock(), "example")
    parsed = writer._CommitteeParticipant__block_models(
        pgp_fixtures.ALL_UIDS_REVOKED_PUBLIC_KEY_ASC, cache.EmailUidLookup({})
    )
    key = parsed[0]
    assert isinstance(key, datatypes.Key)
    before = key.key_model.model_dump(mode="json")
    outcomes = outcome.List[datatypes.Key]()
    outcomes.append_result(key)
    outcomes.append_error(datatypes.PublicKeyError(key, ValueError("rejected")))
    outcomes.append_error(ValueError("no key"))
    write.as_committee_member.return_value.keys.ensure_associated = mock.AsyncMock(return_value=(outcomes, {}))

    with (
        mock.patch.object(atr.api, "_jwt_asf_uid", return_value="alice"),
        mock.patch.object(atr.api.storage, "write", return_value=contextlib.nullcontext(write)),
        mock.patch.object(atr.api.log, "keys_submitted"),
    ):
        response, status = await inspect.unwrap(atr.api.keys_upload)(
            "keys/upload",
            models.api.KeysUploadArgs(filetext=pgp_fixtures.ALL_UIDS_REVOKED_PUBLIC_KEY_ASC, committee="example"),
        )

    assert status == 200
    assert (response["success_count"], response["error_count"]) == (1, 2)
    assert [result["status"] for result in response["results"]] == ["success", "error", "error"]
    for result in response["results"][:2]:
        assert result["key"] == before
        assert any(line.startswith("=") for line in result["key"]["ascii_armored_key"].splitlines())
    assert response["results"][2]["key"] is None
    assert key.key_model.model_dump(mode="json") == before
    assert models.api.validate_keys_upload(response).error_count == 2


def test_keys_user_accepts_keys_from_an_older_server() -> None:
    response = {"endpoint": "/keys/user", "keys": [_certificate().model_dump(mode="json")]}

    key = models.api.validate_keys_user(response).keys[0]

    assert (key.committee_keys, key.primary_and_subkeys) == (None, None)


async def test_keys_user_describes_the_primary_and_subkeys_of_each_key() -> None:
    blocks = [pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC, pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC]
    data = mock.MagicMock()
    data.signing_certificate.return_value.all = mock.AsyncMock(return_value=[_certificate(block) for block in blocks])

    with mock.patch.object(atr.api.db, "session", return_value=contextlib.nullcontext(data)):
        response, _ = await inspect.unwrap(atr.api.keys_user)("keys/user", unsafe.UnsafeStr("alice"))

    expired, revoked = [key["primary_and_subkeys"] for key in response["keys"]]
    names = ("fingerprint", "is_primary", "can_sign", "created", "expires", "revoked")
    created, primary_expires = "2020-01-01T00:00:00Z", "2029-12-29T00:00:00Z"
    assert [tuple(described[name] for name in names) for described in expired] == [
        (pgp_fixtures.EXPIRED_SUBKEY_PRIMARY_FINGERPRINT, True, False, created, primary_expires, False),
        (pgp_fixtures.EXPIRED_SUBKEY_SIGNING_FINGERPRINT, False, True, created, "2020-12-31T00:00:00Z", False),
        (pgp_fixtures.EXPIRED_SUBKEY_ENCRYPTION_FINGERPRINT, False, False, created, primary_expires, False),
    ]
    assert [(described["is_primary"], described["revoked"]) for described in revoked] == [(True, False), (False, True)]


@pytest.mark.parametrize("fingerprint", [pgp_fixtures.EXPIRED_SUBKEY_PRIMARY_FINGERPRINT, "0" * 40])
def test_keys_user_keeps_keys_whose_block_cannot_be_described(fingerprint: str) -> None:
    block = pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC
    stored = _certificate(block)
    stored.fingerprint = fingerprint
    stored.ascii_armored_key = pgp_fixtures.two_certificate_block(block, block)

    with mock.patch.object(atr.api.log, "warning") as warning:
        [key] = atr.api._user_keys_for_response([stored])

    assert (key.fingerprint, key.primary_and_subkeys) == (fingerprint, None)
    warning.assert_called_once()


async def test_keys_user_lists_the_committees_of_each_key(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = sqlalchemy.ext.asyncio.create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(sqlmodel.SQLModel.metadata.create_all)
    maker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=atr.api.db.Session, expire_on_commit=False)
    linked, unlinked = _certificate(), _certificate(pgp_fixtures.RFC9580_V6_PUBLIC_KEY_ASC)
    linked.committees = [sql.Committee(key="example"), sql.Committee(key="other")]
    async with maker() as data:
        data.add_all([linked, unlinked])
        await data.commit()
    monkeypatch.setattr(atr.api.db, "session", maker)

    response, _ = await inspect.unwrap(atr.api.keys_user)("keys/user", unsafe.UnsafeStr("alice"))
    await engine.dispose()

    committee_keys = {key["fingerprint"]: key["committee_keys"] for key in response["keys"]}
    assert committee_keys == {linked.fingerprint: ["example", "other"], unlinked.fingerprint: []}


def _certificate(block: str = pgp_fixtures.ALL_UIDS_REVOKED_PUBLIC_KEY_ASC) -> sql.SigningCertificate:
    return sql.SigningCertificate(
        fingerprint=pgp.certificate_block_fingerprint(block),
        primary_declared_uid="Alice <alice@example.org>",
        secondary_declared_uids=[],
        apache_uid="alice",
        ascii_armored_key=block,
    )
