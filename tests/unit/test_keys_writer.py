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
import pathlib
import unittest.mock as mock
from types import SimpleNamespace

import pytest
import sqlalchemy
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.cache as cache
import atr.db as db
import atr.log as log
import atr.mail as mail
import atr.models.sql as sql
import atr.pgp as pgp
import atr.principal as principal
import atr.storage as storage
import atr.storage.datatypes as datatypes
import atr.storage.outcome as outcome
import atr.storage.writers.keys as keys_writer
import atr.util as util
import tests.unit.pgp_fixtures as pgp_fixtures

_ALPHA_BLOCK = pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC
_ALPHA_FINGERPRINT = pgp_fixtures.EXPIRED_SUBKEY_PRIMARY_FINGERPRINT
_EMBEDDED_V4_EXPIRING_KEY_ASC = """-----BEGIN PGP PUBLIC KEY BLOCK-----
Version: GnuPG v1.4.10 (GNU/Linux)

mI0ES+OoSQEEAJUZ/+fC6DXN2X7Wxl4Huud/+i2qP1hcq+Qnbr7hVCKEnn0edYl+
6xfsKmAMBjl+qTZxPSDSx4r3ciMiIbnvXFtlBAQmji86kqoR6fm9s8BN7LTq7+2/
c2FHVF67D7zES7WgHc4i7CfiZnwXgkLvi5b1jBt+MTAOrFhdobxoy6/XABEBAAGI
twQfAQIAIQUCS+OsRRcMgAEO5b6XkoLYC591QPHM0u2U0hc56QIHAAAKCRA0t9EL
wQjoOrRXBACBqhigTcj8pJY14AkjV+ZzUbm55kJRDPdU7NQ1PSvczm7HZaL3b8Lr
Psa5c5+caVLjsGWkQycQl7lUIGU84KoUfwACQKVVLkqJz8LkL54lLcwkG70+1NH5
xoSNcHHVbYtqDLNeCOq5jEIoXuz44wiWVEfF+/B115PvgwZ63pjH1rRGVGVzdCBL
ZXkgRGVtb25zdHJhdGluZyBSZXZva2VyIFRyb3VibGUgKERPIE5PVCBVU0UpIDx0
ZXN0QGV4YW1wbGUubmV0Poi+BBMBAgAoBQJL46hJAhsDBQkACTqABgsJCAcDAgYV
CAIJCgsEFgIDAQIeAQIXgAAKCRA0t9ELwQjoOgLpA/9/si2QYmietY9a6VlAmMri
mhZeqo6zyn8zrO9RGU7+8jmeb5nVnXw1YmZcw2fiJgI9+tTMkTfomyR6k0EDvcEu
2Mg3USkVnJfrrkPjSL9EajW6VpOUNxlox3ZT1oyEo3OOnVF1gC1reWYfy7Ns9zIB
1leLXbMr86zYdCoXp0Xu4g==
=xsEd
-----END PGP PUBLIC KEY BLOCK-----
"""


@pytest.fixture(autouse=True)
def request_context():
    log.add_context(request_id="req-1")
    yield
    log.clear_context()


@pytest.fixture
async def sqlite_data():
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(sqlmodel.SQLModel.metadata.create_all)
    sessionmaker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    async with sessionmaker() as data:
        yield data
    await engine.dispose()


class Query:
    def __init__(self, value):
        self._value = value
        self.query = mock.MagicMock()

    async def get(self):
        return self._value

    async def all(self):
        return [self._value]

    async def demand(self, error: Exception):
        if self._value is None:
            raise error
        return self._value


class MockData:
    def __init__(self, key, committees_after_commit: dict[str, object]):
        self._key = key
        self._committees_after_commit = committees_after_commit
        self.begin_immediate = mock.AsyncMock()
        self.commit = mock.AsyncMock()
        self.delete = mock.AsyncMock()
        self.execute = mock.AsyncMock()
        self.flush = mock.AsyncMock()

    def signing_certificate(self, **_kwargs):
        return Query(self._key)

    def committee(self, *, key: str, _signing_certificates: bool = False):
        return Query(self._committees_after_commit[key])

    def release(self, *_args, **_kwargs):
        return Query(SimpleNamespace(project=mock.AsyncMock()))


@pytest.mark.parametrize(
    ("owner", "participant", "allowed"),
    [("alice", False, True), ("bob", True, True), ("bob", False, False), (None, True, False)],
)
async def test_associate_fingerprint_checks_key_owner_membership(sqlite_data, owner, participant, allowed):
    sqlite_data.add(sql.Committee(key="alpha", keys_mode=sql.KeysMode.MANUAL))
    sqlite_data.add(_signing_certificate(_ALPHA_FINGERPRINT, apache_uid=owner))
    await sqlite_data.commit()
    writer, write_as = _make_committee_member(sqlite_data, "alpha")
    with (
        mock.patch.object(principal.authoriser_ldap, "cache_refresh", new_callable=mock.AsyncMock) as refresh,
        mock.patch.object(principal.authoriser_ldap, "is_participant_of", return_value=participant) as membership,
        mock.patch.object(writer, "_recheck_committee_drafts", new_callable=mock.AsyncMock) as recheck,
        mock.patch.object(
            writer,
            "autogenerate_keys_file",
            return_value=(outcome.Result(1), outcome.Result(datatypes.KeysPublish.AUTOMATION_DISABLED)),
        ) as publish,
    ):
        result = await writer.associate_fingerprint(_ALPHA_FINGERPRINT)

    assert result.ok is allowed
    links = (await sqlite_data.execute(sqlmodel.select(sql.KeyLink))).scalars().all()
    assert [(link.committee_key, link.key_fingerprint) for link in links] == (
        [("alpha", _ALPHA_FINGERPRINT)] if allowed else []
    )
    assert refresh.await_args_list == ([] if owner in {None, "alice"} else [mock.call(owner)])
    assert membership.call_args_list == ([] if owner in {None, "alice"} else [mock.call(owner, "alpha")])
    if allowed:
        recheck.assert_awaited_once_with("alpha")
        publish.assert_awaited_once_with()
        write_as.append_to_audit_log.assert_called_once()
    else:
        error = result.error_or_none()
        assert isinstance(error, storage.AccessError)
        assert error.status == 403
        recheck.assert_not_awaited()
        publish.assert_not_awaited()
        write_as.append_to_audit_log.assert_not_called()


def test_block_downgrade_reason_compares_the_named_certificate() -> None:
    fingerprint = pgp_fixtures.EXPIRED_SUBKEY_PRIMARY_FINGERPRINT
    stored = pgp_fixtures.two_certificate_block(
        pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC, pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC
    )

    assert keys_writer._block_downgrade_reason(fingerprint, stored, pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC) is None


def test_block_models_splits_a_two_certificate_block() -> None:
    writer, _write_as = _make_committee_member(MockData(None, committees_after_commit={}), "test")
    block = pgp_fixtures.two_certificate_block(
        pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC, pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC
    )

    keys = writer._CommitteeParticipant__block_models(block, keys_writer.cache.EmailUidLookup({}))

    fingerprints = [key.key_model.fingerprint for key in keys if isinstance(key, keys_writer.datatypes.Key)]
    assert fingerprints == [
        pgp_fixtures.EXPIRED_SUBKEY_PRIMARY_FINGERPRINT,
        pgp_fixtures.REVOKED_SUBKEY_PRIMARY_FINGERPRINT,
    ]
    for key in keys:
        assert isinstance(key, keys_writer.datatypes.Key)
        own = pgp.certificate_for_fingerprint(key.key_model.ascii_armored_key, key.key_model.fingerprint)
        assert own is not None
        assert key.key_model.ascii_armored_key != block


def test_block_models_keeps_the_raw_bytes_of_a_single_certificate_block() -> None:
    writer, _write_as = _make_committee_member(MockData(None, committees_after_commit={}), "test")

    keys = writer._CommitteeParticipant__block_models(_ALPHA_BLOCK, keys_writer.cache.EmailUidLookup({}))

    assert len(keys) == 1
    assert isinstance(keys[0], keys_writer.datatypes.Key)
    assert keys[0].input == pgp._dearmored(_ALPHA_BLOCK)
    assert pgp.certificate_block_fingerprint(keys[0].key_model.ascii_armored_key) == _ALPHA_FINGERPRINT


def test_block_models_reports_a_failing_certificate_without_losing_its_siblings() -> None:
    writer, _write_as = _make_committee_member(MockData(None, committees_after_commit={}), "test")
    block = pgp_fixtures.two_certificate_block(
        pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC, pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC
    )
    strengths = iter([None, ValueError("too weak")])

    def validate(_public_key) -> None:
        if (error := next(strengths)) is not None:
            raise error

    with mock.patch.object(keys_writer, "_validate_key_strength", side_effect=validate):
        keys = writer._CommitteeParticipant__block_models(block, keys_writer.cache.EmailUidLookup({}))

    assert isinstance(keys[0], keys_writer.datatypes.Key)
    assert keys[0].key_model.fingerprint == pgp_fixtures.EXPIRED_SUBKEY_PRIMARY_FINGERPRINT
    assert isinstance(keys[1], ValueError)


def test_block_models_rejects_a_keys_file_over_its_packet_budget(monkeypatch) -> None:
    writer, _write_as = _make_committee_member(MockData(None, committees_after_commit={}), "test")
    block = pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC
    _, packets = pgp.certificate_parts(block)
    monkeypatch.setattr(keys_writer, "_MAX_PACKETS_PER_REQUEST", packets)
    lookup = keys_writer.cache.EmailUidLookup({})

    assert len(writer._CommitteeParticipant__block_models(block, lookup)) == 1
    with pytest.raises(pgp.LimitError, match="KEYS file has more than"):
        writer._CommitteeParticipant__block_models(block + block, lookup)


def test_block_models_rejects_a_keys_file_over_the_byte_limit(monkeypatch) -> None:
    writer, _write_as = _make_committee_member(MockData(None, committees_after_commit={}), "test")
    text = "\u00e9" * 8
    monkeypatch.setattr(keys_writer.constants, "KEYS_FILE_LIMIT_BYTES", len(text) + 1)

    with pytest.raises(pgp.LimitError, match="larger than"):
        writer._CommitteeParticipant__block_models(text, keys_writer.cache.EmailUidLookup({}))


async def test_check_svn_change_alerts_only_on_new_off_roster_or_refused_keys(sqlite_data):
    sqlite_data.add(sql.Committee(key="alpha", committee_members=["example.member"]))
    await sqlite_data.commit()
    old = datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)
    new = datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)
    existing = _generated_public_key("Example Former <example.former@apache.org>", old)
    off_roster = _generated_public_key("Example Signer <example.signer@apache.org>", old)
    on_roster = _generated_public_key("Example Member <example.member@apache.org>", old)
    refused = _generated_public_key("Example Member <example.member@apache.org>", new, rsa_bits=2048)
    writer, _write_as = _make_foundation_admin(sqlite_data, "alpha")

    await writer.check_svn_change(
        123, "example.member", {"KEYS": existing}, {"KEYS": "\n".join([existing, off_roster, on_roster, refused])}
    )

    tasks = (await sqlite_data.execute(sqlmodel.select(sql.Task))).scalars().all()
    assert [task.task_args["email_to"] for task in tasks] == [mail.INFRASTRUCTURE_ALERT_ADDRESS]
    body = tasks[0].task_args["body"]
    assert f"{pgp.certificate_block_fingerprint(off_roster).upper()} claims example.signer@apache.org" in body
    assert f"{pgp.certificate_block_fingerprint(refused).upper()} would be refused by ATR: RSA key size 2048" in body
    assert pgp.certificate_block_fingerprint(existing).upper() not in body
    assert pgp.certificate_block_fingerprint(on_roster).upper() not in body


@pytest.mark.asyncio
async def test_database_add_model_writes_a_genesis_row_and_audits_the_insert(sqlite_data):
    writer, _write, write_as = _make_foundation_committer_with_audit(sqlite_data)
    key = _parsed_key(_ALPHA_BLOCK)
    key.key_model.apache_uid = "alice"

    result, publications = await writer._FoundationCommitter__database_add_model(key, "web:req-1")

    assert result.result_or_raise().status == datatypes.KeyStatus.INSERTED
    assert publications == {}
    rows = await sqlite_data.key_attestable(fingerprint=_ALPHA_FINGERPRINT).all()
    assert [(row.seq, row.operation, row.source, row.actor, row.role) for row in rows] == [
        (1, sql.KeyOperation.REVISE, "web:req-1", "alice", sql.KeyRole.USER)
    ]
    assert (rows[0].deletions, rows[0].input) == (None, pgp._dearmored(_ALPHA_BLOCK))
    stored = await sqlite_data.signing_certificate(fingerprint=_ALPHA_FINGERPRINT).get()
    assert stored is not None
    assert pgp.fold_deltas([(None, rows[0].additions)]) == pgp.certificate_placements(stored.ascii_armored_key)
    audit_kwargs = write_as.append_to_audit_log.call_args.kwargs
    assert (audit_kwargs["action"], audit_kwargs["asf_uid"]) == ("key_insert", "alice")
    assert audit_kwargs["fingerprint"] == _ALPHA_FINGERPRINT


def test_deduplicate_keys_keeps_identical_copies_once() -> None:
    armored = pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC
    re_armored = keys_writer.openpgp.composed.SignedPublicKey.from_armor(armored)[0].to_armored()

    deduplicated = keys_writer._deduplicate_keys([_parsed_key(armored), _parsed_key(re_armored)])

    assert len(deduplicated) == 1
    assert isinstance(deduplicated[0], keys_writer.datatypes.Key)


def test_deduplicate_keys_merges_the_copies_of_one_certificate() -> None:
    full = pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC
    stripped = pgp_fixtures.block_without_signature_type(full, 0x28)
    other = _parsed_key(_ALPHA_BLOCK)

    deduplicated = keys_writer._deduplicate_keys([_parsed_key(stripped), other, _parsed_key(full)])

    assert len(deduplicated) == 2
    assert isinstance(deduplicated[0], keys_writer.datatypes.Key)
    assert deduplicated[0].key_model.ascii_armored_key == pgp.merge_certificate_blocks([full])
    assert deduplicated[0].input == pgp._dearmored(stripped) + pgp._dearmored(full)
    assert deduplicated[1] is other


@pytest.mark.asyncio
async def test_database_add_models_links_a_stored_key_whose_reimport_is_a_subset(sqlite_data):
    full = pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC
    fingerprint = pgp_fixtures.REVOKED_SUBKEY_PRIMARY_FINGERPRINT
    sqlite_data.add(keys_writer.sql.Committee(key="alpha"))
    sqlite_data.add(_signing_certificate(fingerprint, apache_uid="alice", armored=full))
    sqlite_data.add(_genesis_row(fingerprint, full, "alice"))
    await sqlite_data.commit()
    writer, _write_as = _make_committee_member(sqlite_data, "alpha")
    outcomes = outcome.List[keys_writer.datatypes.Key]()
    outcomes.append_result(_parsed_key(pgp_fixtures.block_without_signature_type(full, 0x28)))

    with mock.patch.object(writer, "_recheck_committee_drafts", new_callable=mock.AsyncMock):
        outcomes, _publications = await writer._CommitteeParticipant__database_add_models(outcomes, "web:req-1")

    assert outcomes.error_count == 0
    assert outcomes.results()[0].status == datatypes.KeyStatus.LINKED
    kept = await sqlite_data.signing_certificate(fingerprint=fingerprint).get()
    assert (kept is not None) and (kept.ascii_armored_key == full)
    rows = await sqlite_data.key_attestable(fingerprint=fingerprint).all()
    assert [(row.seq, row.source, row.role) for row in rows] == [(1, "web:seed", sql.KeyRole.USER)]
    links = (await sqlite_data.execute(sqlmodel.select(keys_writer.sql.KeyLink))).all()
    assert [(link[0].committee_key, link[0].key_fingerprint) for link in links] == [("alpha", fingerprint)]


async def test_database_add_models_preserves_stored_armor_on_unchanged_reimport(sqlite_data):
    stored = "\n".join(line for line in _ALPHA_BLOCK.splitlines() if not line.startswith("=")) + "\n"
    await _seed_committee_key(sqlite_data, "alpha", _ALPHA_FINGERPRINT, stored)
    writer, _write_as = _make_committee_member(sqlite_data, "alpha")
    outcomes = outcome.List[datatypes.Key]()
    outcomes.append_result(_parsed_key(_ALPHA_BLOCK))

    outcomes, publications = await writer._CommitteeParticipant__database_add_models(outcomes, "web:req-2")

    assert outcomes.results()[0].status == datatypes.KeyStatus.PARSED
    assert publications == {}
    certificate = await sqlite_data.signing_certificate(fingerprint=_ALPHA_FINGERPRINT).demand(RuntimeError("missing"))
    assert certificate.ascii_armored_key == stored
    rows = await sqlite_data.key_attestable(fingerprint=_ALPHA_FINGERPRINT).all()
    assert [(row.seq, row.source) for row in rows] == [(1, "web:seed")]


@pytest.mark.asyncio
async def test_database_add_models_stores_the_other_keys_when_one_fails(sqlite_data):
    sqlite_data.add(keys_writer.sql.Committee(key="alpha"))
    sqlite_data.add(_signing_certificate(_ALPHA_FINGERPRINT, apache_uid="alice", armored=_ALPHA_BLOCK))
    await sqlite_data.commit()
    writer, write_as = _make_committee_member(sqlite_data, "alpha")
    outcomes = outcome.List[keys_writer.datatypes.Key]()
    outcomes.append_result(_parsed_key(_ALPHA_BLOCK))
    outcomes.append_result(_parsed_key(pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC))

    with mock.patch.object(writer, "_recheck_committee_drafts", new_callable=mock.AsyncMock):
        outcomes, _publications = await writer._CommitteeParticipant__database_add_models(outcomes, "web:req-1")

    errors = [str(error) for error in outcomes.errors()]
    assert (outcomes.result_count, outcomes.error_count) == (1, 1)
    assert "has no log" in errors[0]
    assert outcomes.results()[0].status == datatypes.KeyStatus.INSERTED | datatypes.KeyStatus.LINKED
    assert await sqlite_data.key_attestable(fingerprint=_ALPHA_FINGERPRINT).all() == []
    rows = await sqlite_data.key_attestable(fingerprint=pgp_fixtures.REVOKED_SUBKEY_PRIMARY_FINGERPRINT).all()
    assert [(row.seq, row.source) for row in rows] == [(1, "web:req-1")]
    links = (await sqlite_data.execute(sqlmodel.select(keys_writer.sql.KeyLink))).all()
    assert [(link[0].committee_key, link[0].key_fingerprint) for link in links] == [
        ("alpha", pgp_fixtures.REVOKED_SUBKEY_PRIMARY_FINGERPRINT)
    ]
    write_as.append_to_audit_log.assert_called_once()
    audit_kwargs = write_as.append_to_audit_log.call_args.kwargs
    assert (audit_kwargs["action"], audit_kwargs["committee_key"], audit_kwargs["linked"]) == (
        "key_insert",
        "alpha",
        True,
    )
    assert audit_kwargs["fingerprint"] == pgp_fixtures.REVOKED_SUBKEY_PRIMARY_FINGERPRINT


@pytest.mark.asyncio
async def test_delete_committee_keys_audits_committed_delete_when_sync_fails(sqlite_data):
    await _seed_committee_key(sqlite_data, "alpha", _ALPHA_FINGERPRINT, _ALPHA_BLOCK)
    writer, write_as = _make_foundation_admin(sqlite_data, "alpha")
    error_message = "Failed to remove KEYS file for committee alpha: permission denied"

    with mock.patch.object(
        writer,
        "_sync_committee_keys_file",
        new=mock.AsyncMock(side_effect=storage.AccessError(error_message)),
    ):
        with pytest.raises(storage.AccessError, match="permission denied"):
            await writer.delete_committee_keys(datatypes.KeySource.WEB)

    assert write_as.append_to_audit_log.call_count == 2

    delete_audit = write_as.append_to_audit_log.call_args_list[0].kwargs
    sync_failure_audit = write_as.append_to_audit_log.call_args_list[1].kwargs

    assert delete_audit["committee_key"] == "alpha"
    assert delete_audit["keys_unlinked"] == 1
    assert delete_audit["keys_deleted"] == 1
    assert delete_audit["fingerprints"] == [_ALPHA_FINGERPRINT]

    assert sync_failure_audit["action"] == "delete_committee_keys_sync_failed"
    assert sync_failure_audit["committee_key"] == "alpha"
    assert sync_failure_audit["error"] == error_message

    key = await sqlite_data.signing_certificate(fingerprint=_ALPHA_FINGERPRINT, deleted=True).get()
    assert key is not None


@pytest.mark.asyncio
async def test_delete_committee_keys_removes_links_and_orphaned_keys(sqlite_data):
    await _seed_committee_key(sqlite_data, "alpha", _ALPHA_FINGERPRINT, _ALPHA_BLOCK)
    sqlite_data.add(keys_writer.sql.Committee(key="beta"))
    sqlite_data.add(_signing_certificate("fp2", apache_uid="bob"))
    await sqlite_data.commit()
    sqlite_data.add(keys_writer.sql.KeyLink(committee_key="alpha", key_fingerprint="fp2"))
    sqlite_data.add(keys_writer.sql.KeyLink(committee_key="beta", key_fingerprint="fp2"))
    await sqlite_data.commit()
    writer, write_as = _make_foundation_admin(sqlite_data, "alpha")

    with mock.patch.object(writer, "_sync_committee_keys_file", new_callable=mock.AsyncMock) as mock_sync:
        mock_sync.return_value = (0, outcome.Result(keys_writer.datatypes.KeysPublish.SVN_NOT_CONFIGURED))
        num_unlinked, num_deleted, _ = await writer.delete_committee_keys(datatypes.KeySource.WEB)

    assert num_unlinked == 2
    assert num_deleted == 1
    orphaned = await sqlite_data.signing_certificate(fingerprint=_ALPHA_FINGERPRINT, deleted=True).get()
    assert orphaned is not None
    rows = await sqlite_data.key_attestable(fingerprint=_ALPHA_FINGERPRINT).all()
    assert [(row.seq, row.operation, row.source, row.role) for row in rows] == [
        (1, sql.KeyOperation.REVISE, "web:seed", sql.KeyRole.USER),
        (2, sql.KeyOperation.DELETE, "web:req-1", sql.KeyRole.USER),
    ]
    assert (rows[1].deletions, rows[1].additions) == (None, None)
    shared = await sqlite_data.signing_certificate(fingerprint="fp2").get()
    assert shared is not None
    assert shared.deleted is None
    links = (await sqlite_data.execute(sqlmodel.select(keys_writer.sql.KeyLink))).all()
    assert [(link[0].committee_key, link[0].key_fingerprint) for link in links] == [("beta", "fp2")]
    mock_sync.assert_awaited_once_with("alpha")
    write_as.append_to_audit_log.assert_called_once()
    audit_kwargs = write_as.append_to_audit_log.call_args[1]
    assert audit_kwargs["asf_uid"] == "alice"
    assert audit_kwargs["committee_key"] == "alpha"
    assert audit_kwargs["keys_unlinked"] == 2
    assert audit_kwargs["keys_deleted"] == 1
    assert set(audit_kwargs["fingerprints"]) == {_ALPHA_FINGERPRINT, "fp2"}


@pytest.mark.asyncio
async def test_delete_committee_keys_returns_zero_when_no_keys(sqlite_data):
    sqlite_data.add(keys_writer.sql.Committee(key="alpha", keys_mode=keys_writer.sql.KeysMode.AUTOMATIC))
    await sqlite_data.commit()
    writer, write_as = _make_foundation_admin(sqlite_data, "alpha")

    num_unlinked, num_deleted, _ = await writer.delete_committee_keys(datatypes.KeySource.WEB)

    assert num_unlinked == 0
    assert num_deleted == 0
    write_as.append_to_audit_log.assert_not_called()


@pytest.mark.asyncio
async def test_dissociate_fingerprints_removes_links_and_keeps_certificates(sqlite_data):
    sqlite_data.add(keys_writer.sql.Committee(key="alpha", keys_mode=keys_writer.sql.KeysMode.AUTOMATIC))
    sqlite_data.add(_signing_certificate("fp1", apache_uid="alice"))
    await sqlite_data.commit()
    sqlite_data.add(keys_writer.sql.KeyLink(committee_key="alpha", key_fingerprint="fp1"))
    sqlite_data.add(keys_writer.sql.Committee(key="beta"))
    sqlite_data.add(_signing_certificate("fp2", apache_uid="bob"))
    await sqlite_data.commit()
    sqlite_data.add(keys_writer.sql.KeyLink(committee_key="alpha", key_fingerprint="fp2"))
    sqlite_data.add(keys_writer.sql.KeyLink(committee_key="beta", key_fingerprint="fp2"))
    await sqlite_data.commit()
    writer, write_as = _make_foundation_admin(sqlite_data, "alpha")

    with mock.patch.object(writer, "_sync_committee_keys_file", new_callable=mock.AsyncMock) as mock_sync:
        mock_sync.return_value = (0, outcome.Result(keys_writer.datatypes.KeysPublish.AUTOMATION_DISABLED))
        removed, publication = await writer.dissociate_fingerprints(["fp1", "fp2", "fp9"])

    assert removed == ["fp1", "fp2"]
    assert publication is not None
    assert publication.result_or_none() is keys_writer.datatypes.KeysPublish.AUTOMATION_DISABLED
    for fingerprint in ("fp1", "fp2"):
        certificate = await sqlite_data.signing_certificate(fingerprint=fingerprint).get()
        assert certificate is not None
        assert certificate.deleted is None
    links = (await sqlite_data.execute(sqlmodel.select(keys_writer.sql.KeyLink))).all()
    assert [(link[0].committee_key, link[0].key_fingerprint) for link in links] == [("beta", "fp2")]
    mock_sync.assert_awaited_once_with("alpha")
    write_as.append_to_audit_log.assert_called_once()
    audit_kwargs = write_as.append_to_audit_log.call_args[1]
    assert audit_kwargs["action"] == "key_dissociate_committee"
    assert audit_kwargs["committee_key"] == "alpha"
    assert audit_kwargs["fingerprints"] == ["fp1", "fp2"]


@pytest.mark.asyncio
async def test_delete_key_removal_publishes_empty_keys_file(sqlite_data):
    await _seed_committee_key(sqlite_data, "alpha", _ALPHA_FINGERPRINT, _ALPHA_BLOCK)
    writer, _write, write_as = _make_foundation_committer_with_audit(sqlite_data)

    publish = mock.AsyncMock(return_value=outcome.Result(datatypes.KeysPublish.PUBLISHED))
    with mock.patch.object(writer, "_publish_keys_to_svn", publish):
        result = await writer.delete_key(_ALPHA_FINGERPRINT, datatypes.KeySource.WEB)

    assert isinstance(result, outcome.Result)
    publish.assert_awaited_once()
    assert publish.await_args.args[1] is None
    write_as.append_to_audit_log.assert_called_once()
    audit_kwargs = write_as.append_to_audit_log.call_args.kwargs
    assert audit_kwargs["action"] == "key_delete"
    assert audit_kwargs["fingerprint"] == _ALPHA_FINGERPRINT
    assert audit_kwargs["committee_keys"] == ["alpha"]
    rows = await sqlite_data.key_attestable(fingerprint=_ALPHA_FINGERPRINT).all()
    assert [(row.seq, row.operation) for row in rows] == [(1, sql.KeyOperation.REVISE), (2, sql.KeyOperation.DELETE)]


@pytest.mark.asyncio
async def test_ensure_allows_key_without_apache_uid_for_bulk_import() -> None:
    data = MockData(None, committees_after_commit={})
    writer, _write_as = _make_foundation_admin(data, "alpha")
    key = keys_writer.datatypes.Key(
        status=keys_writer.datatypes.KeyStatus.PARSED,
        key_model=_signing_certificate("fp1", apache_uid=None),
    )
    database_outcomes = outcome.List(outcome.Result(key))
    lookup = keys_writer.cache.EmailUidLookup({})

    with (
        mock.patch.object(
            keys_writer.cache, "email_uid_view_or_live", new=mock.AsyncMock(return_value=lookup)
        ) as email_uid_view,
        mock.patch.object(writer, "_CommitteeParticipant__block_models", return_value=[key]) as block_models,
        mock.patch.object(
            writer,
            "_CommitteeParticipant__database_add_models",
            new=mock.AsyncMock(return_value=(database_outcomes, {})),
        ) as database_add_models,
    ):
        result, publications = await writer._CommitteeParticipant__ensure("keys text", "web:req-1")

    assert result is database_outcomes
    assert publications == {}
    email_uid_view.assert_awaited_once()
    block_models.assert_called_once_with("keys text", lookup)
    database_add_models.assert_awaited_once()
    parsed_outcomes = database_add_models.await_args.args[0]
    assert parsed_outcomes.result_count == 1


@pytest.mark.asyncio
async def test_ensure_rejects_a_keys_file_over_budget_before_the_database(monkeypatch) -> None:
    data = MockData(None, committees_after_commit={})
    writer, _write_as = _make_foundation_admin(data, "alpha")
    monkeypatch.setattr(keys_writer, "_MAX_ARMOR_BLOCKS_PER_REQUEST", 1)
    text = pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC + pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC

    with (
        mock.patch.object(
            keys_writer.cache,
            "email_uid_view_or_live",
            new=mock.AsyncMock(return_value=keys_writer.cache.EmailUidLookup({})),
        ),
        mock.patch.object(
            writer, "_CommitteeParticipant__database_add_models", new=mock.AsyncMock()
        ) as database_add_models,
    ):
        result, publications = await writer._CommitteeParticipant__ensure(text, "web:req-1")

    assert (result.result_count, result.error_count) == (0, 1)
    assert "more than 1 key blocks" in str(result.errors()[0])
    assert publications == {}
    database_add_models.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_stored_one_accepts_key_with_apache_uid() -> None:
    data = MockData(None, committees_after_commit={})
    writer, _write, _write_as = _make_foundation_committer_with_audit(data)
    key = keys_writer.datatypes.Key(
        status=keys_writer.datatypes.KeyStatus.PARSED,
        key_model=_signing_certificate("fp1", apache_uid="alice"),
    )
    database_outcome = outcome.Result(key)

    with (
        mock.patch.object(keys_writer.cache, "email_uid_view_or_live", new=mock.AsyncMock()) as email_uid_view,
        mock.patch.object(keys_writer.util, "parse_key_blocks", return_value=["block-one"]),
        mock.patch.object(writer, "_FoundationCommitter__block_model_create", return_value=key) as block_model_create,
        mock.patch.object(writer, "_FoundationCommitter__block_model") as block_model,
        mock.patch.object(
            writer,
            "_FoundationCommitter__database_add_model",
            new=mock.AsyncMock(return_value=(database_outcome, {})),
        ) as database_add_model,
    ):
        result, publications = await writer.ensure_stored_one("keys text", datatypes.KeySource.WEB)

    assert result is database_outcome
    assert publications == {}
    email_uid_view.assert_not_awaited()
    block_model_create.assert_called_once()
    assert block_model_create.call_args.args[0] == "block-one"
    assert isinstance(block_model_create.call_args.args[1], keys_writer.cache.EmailUidLookup)
    block_model.assert_not_called()
    database_add_model.assert_awaited_once_with(key, "web:req-1")


@pytest.mark.asyncio
async def test_ensure_stored_one_accepts_test_key_without_email_cache() -> None:
    data = MockData(None, committees_after_commit={})
    writer, _write, _write_as = _make_foundation_committer_with_audit(data, asf_uid="test")
    key_text = _playwright_test_key_text()

    with (
        mock.patch.object(keys_writer.config, "is_test_mode", return_value=True),
        mock.patch.object(
            keys_writer.cache,
            "email_uid_view_or_live",
            new=mock.AsyncMock(side_effect=AssertionError("cache should not be needed for the test key")),
        ) as email_uid_view,
        mock.patch.object(
            writer,
            "_FoundationCommitter__database_add_model",
            new=mock.AsyncMock(side_effect=lambda key, _source: (outcome.Result(key), {})),
        ) as database_add_model,
    ):
        result, _publications = await writer.ensure_stored_one(key_text, datatypes.KeySource.WEB)

    key = result.result_or_raise()
    assert key.key_model.apache_uid == "test"
    assert key.key_model.fingerprint == "557f8d855def8bbe2dc5603b64c271bb87b7fe7b"
    email_uid_view.assert_not_awaited()
    database_add_model.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_stored_one_rejects_a_block_with_two_keys() -> None:
    data = MockData(None, committees_after_commit={})
    writer, _write, _write_as = _make_foundation_committer_with_audit(data)
    block = pgp_fixtures.two_certificate_block(
        pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC, pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC
    )

    result, publications = await writer.ensure_stored_one(block, datatypes.KeySource.WEB)

    assert publications == {}
    assert "contains 2 keys" in str(result.error_or_none())


@pytest.mark.asyncio
async def test_ensure_stored_one_rejects_key_without_apache_uid() -> None:
    data = MockData(None, committees_after_commit={})
    writer, _write, _write_as = _make_foundation_committer_with_audit(data)
    key = keys_writer.datatypes.Key(
        status=keys_writer.datatypes.KeyStatus.PARSED,
        key_model=_signing_certificate("fp1", apache_uid=None),
    )
    lookup = keys_writer.cache.EmailUidLookup({})

    with (
        mock.patch.object(
            keys_writer.cache, "email_uid_view_or_live", new=mock.AsyncMock(return_value=lookup)
        ) as email_uid_view,
        mock.patch.object(keys_writer.util, "parse_key_blocks", return_value=["block-one"]),
        mock.patch.object(
            writer, "_FoundationCommitter__block_model_create", side_effect=[key, key]
        ) as block_model_create,
        mock.patch.object(
            writer,
            "_FoundationCommitter__database_add_model",
            new=mock.AsyncMock(),
        ) as database_add_model,
    ):
        result, publications = await writer.ensure_stored_one("keys text", datatypes.KeySource.WEB)

    assert isinstance(result, outcome.Error)
    assert publications == {}
    error = result.error_or_none()
    assert isinstance(error, keys_writer.datatypes.UnknownApacheUidError)
    assert str(error) == "OpenPGP key could not be associated with an ASF UID. Import it through a KEYS file instead."
    email_uid_view.assert_awaited_once()
    assert block_model_create.call_count == 2
    assert all(call.args[0] == "block-one" for call in block_model_create.call_args_list)
    assert isinstance(block_model_create.call_args_list[0].args[1], keys_writer.cache.EmailUidLookup)
    assert block_model_create.call_args_list[1].args[1] is lookup
    database_add_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_uses_cached_email_lookup_for_bulk_import() -> None:
    data = MockData(None, committees_after_commit={})
    writer, _write_as = _make_foundation_admin(data, "alpha")
    database_outcomes = outcome.List()
    lookup = keys_writer.cache.EmailUidLookup({"deadbeef": "alice"})

    with (
        mock.patch.object(
            keys_writer.cache, "email_uid_view_or_live", new=mock.AsyncMock(return_value=lookup)
        ) as email_uid_view,
        mock.patch.object(
            writer,
            "_CommitteeParticipant__block_models",
            return_value=[SimpleNamespace(fingerprint="one"), SimpleNamespace(fingerprint="two")],
        ) as block_models,
        mock.patch.object(
            writer,
            "_CommitteeParticipant__database_add_models",
            new=mock.AsyncMock(return_value=(database_outcomes, {})),
        ) as database_add_models,
    ):
        result, _publications = await writer._CommitteeParticipant__ensure("keys text", "web:req-1")

    assert result is database_outcomes
    email_uid_view.assert_awaited_once()
    block_models.assert_called_once_with("keys text", lookup)
    database_add_models.assert_awaited_once()
    parsed_outcomes = database_add_models.await_args.args[0]
    assert parsed_outcomes.result_count == 2


def test_key_expires_at_uses_v4_user_binding_expiration() -> None:
    key, _ = keys_writer.openpgp.composed.SignedPublicKey.from_armor(_EMBEDDED_V4_EXPIRING_KEY_ASC)
    user = next(iter(key.details.users))
    binding_signature = user.signatures[0]

    expires = pgp.key_expires_at(key)

    assert expires == datetime.datetime.fromtimestamp(
        key.created_at + binding_signature.key_expiration_time(),
        datetime.UTC,
    )


def test_key_length_returns_dsa_bits() -> None:
    key = SimpleNamespace(
        public_key_algorithm="dsa",
        public_params=SimpleNamespace(rsa_bits=None, dsa_bits=3072, curve_bits=None),
    )

    length = keys_writer._key_length(key)

    assert length == 3072


def test_validate_signing_floor_ignores_weak_keys_which_cannot_sign(monkeypatch) -> None:
    facts = [
        _signing_key_facts("aa", algorithm="rsa", length_bits=4096, can_sign=True, revoked=False),
        _signing_key_facts("bb", algorithm="rsa", length_bits=1024, can_sign=False, revoked=False),
        _signing_key_facts("cc", algorithm="dsa", length_bits=1024, can_sign=True, revoked=True),
    ]
    monkeypatch.setattr(pgp, "signing_key_facts", lambda key: facts)

    keys_writer._validate_signing_floor(SimpleNamespace())


def test_validate_signing_floor_rejects_a_live_weak_signing_subkey(monkeypatch) -> None:
    facts = [
        _signing_key_facts("aa", algorithm="rsa", length_bits=4096, can_sign=False, revoked=False),
        _signing_key_facts("bb", algorithm="rsa", length_bits=1024, can_sign=True, revoked=False),
    ]
    monkeypatch.setattr(pgp, "signing_key_facts", lambda key: facts)

    with pytest.raises(ValueError, match="Signing key BB: RSA key of 1024 bits is below the minimum of 2048 bits"):
        keys_writer._validate_signing_floor(SimpleNamespace())


def test_validate_signing_floor_rejects_a_live_dsa_signing_key_of_any_size(monkeypatch) -> None:
    facts = [_signing_key_facts("aa", algorithm="dsa", length_bits=3072, can_sign=True, revoked=False)]
    monkeypatch.setattr(pgp, "signing_key_facts", lambda key: facts)

    with pytest.raises(ValueError, match="Signing key AA: DSA keys may no longer sign releases"):
        keys_writer._validate_signing_floor(SimpleNamespace())


async def test_keys_file_text_keeps_user_id_line_breaks_out_of_the_armor_headers(sqlite_data):
    original = pgp_fixtures.ALL_UIDS_REVOKED_PUBLIC_KEY_ASC
    fingerprint = pgp.certificate_block_fingerprint(original)
    certificate = _signing_certificate(fingerprint, apache_uid="alice", armored=original)
    certificate.primary_declared_uid = "0\n\nmQENBA==\n=AAAA\nz@apache.org"
    sqlite_data.add(sql.Committee(key="alpha"))
    sqlite_data.add(certificate)
    sqlite_data.add(sql.KeyLink(committee_key="alpha", key_fingerprint=fingerprint))
    await sqlite_data.commit()
    writer, _write_as = _make_committee_member(sqlite_data, "alpha")

    [block] = util.parse_key_blocks(await writer.keys_file_text("alpha"))

    assert block.splitlines()[1:4] == [f"Comment: {fingerprint.upper()}", "Comment:  (alice)", ""]
    assert pgp._dearmored(block) == pgp._dearmored(original)


async def test_keys_file_text_rearmors_stored_unpadded_certificates(sqlite_data):
    originals = [pgp_fixtures.ALL_UIDS_REVOKED_PUBLIC_KEY_ASC, pgp_fixtures.REVOKED_PRIMARY_UID_PUBLIC_KEY_ASC]
    stored = ["\n".join(line for line in block.splitlines() if not line.startswith("=")) + "\n" for block in originals]
    fingerprints = [pgp.certificate_block_fingerprint(block) for block in originals]
    sqlite_data.add(sql.Committee(key="alpha"))
    for fingerprint, block in zip(fingerprints, stored, strict=True):
        sqlite_data.add(_signing_certificate(fingerprint, apache_uid="alice", armored=block))
        sqlite_data.add(sql.KeyLink(committee_key="alpha", key_fingerprint=fingerprint))
    await sqlite_data.commit()
    writer, _write_as = _make_committee_member(sqlite_data, "alpha")

    rendered = util.parse_key_blocks(await writer.keys_file_text("alpha"))

    assert len(rendered) == len(originals)
    assert len(pgp._dearmored(stored[0])) % 3 == 0
    assert [pgp.certificate_block_fingerprint(block) for block in rendered] == fingerprints
    assert [block.splitlines()[-2] for block in rendered] == ["=mT6V", "=UwRL"]
    for fingerprint, original, block in zip(fingerprints, originals, rendered, strict=True):
        assert pgp._dearmored(block) == pgp._dearmored(original)
        assert f"Comment: {fingerprint.upper()}\nComment: alice@example.org (alice)\n" in block
    assert not sqlite_data.dirty
    certificates = await sqlite_data.signing_certificate().all()
    assert {key.fingerprint: key.ascii_armored_key for key in certificates} == dict(
        zip(fingerprints, stored, strict=True)
    )


async def test_keys_file_text_rejects_invalid_stored_armor_before_publication():
    certificate = _public_key("bad-key", ascii_armored_key=_ALPHA_BLOCK * 2)
    data = MockData(None, {"alpha": _committee("alpha", [certificate])})
    writer, _write_as = _make_committee_member(data, "alpha")

    with mock.patch.object(writer, "_publish_keys_to_svn", new_callable=mock.AsyncMock) as publish:
        with pytest.raises(ValueError, match="bad-key: Expected exactly one complete"):
            await writer._sync_committee_keys_file("alpha")
    publish.assert_not_awaited()


def test_certificate_records_its_latest_self_signature() -> None:
    key, _ = keys_writer.openpgp.composed.SignedPublicKey.from_armor(_EMBEDDED_V4_EXPIRING_KEY_ASC)
    data = MockData(None, committees_after_commit={})
    writer, _write, _write_as = _make_foundation_committer_with_audit(data)

    key_model = writer.public_key_model(
        key, keys_writer.cache.EmailUidLookup({}), original_key_block=_EMBEDDED_V4_EXPIRING_KEY_ASC
    )
    latest_self_signature = pgp.latest_self_signature(key)

    assert latest_self_signature is not None
    assert key_model.latest_self_signature == datetime.datetime.fromtimestamp(
        latest_self_signature.created(), datetime.UTC
    )


def test_expiry_is_recorded_against_the_signing_key_not_the_certificate() -> None:
    key, _ = keys_writer.openpgp.composed.SignedPublicKey.from_armor(_EMBEDDED_V4_EXPIRING_KEY_ASC)
    user = next(iter(key.details.users))
    binding_signature = user.signatures[0]

    # Expiry is per key, so it belongs to the SigningKey rows and not to the certificate above them
    assert not hasattr(sql.SigningCertificate, "expires")
    primary = next(facts for facts in pgp.signing_key_facts(key) if facts.is_primary)

    assert primary.expires == datetime.datetime.fromtimestamp(
        key.created_at + binding_signature.key_expiration_time(), datetime.UTC
    )


@pytest.mark.asyncio
async def test_publish_keys_to_svn_distinguishes_publication_states() -> None:
    writer, _write, _write_as = _make_foundation_committer_with_audit(MockData(None, committees_after_commit={}))
    committee = _committee("alpha", [])

    with mock.patch.object(keys_writer.config, "get", return_value=SimpleNamespace(SVN_PUBLISH_URL=None)):
        unconfigured = await writer._publish_keys_to_svn(committee, None)
    with (
        mock.patch.object(
            keys_writer.config, "get", return_value=SimpleNamespace(SVN_PUBLISH_URL="https://svn.example/dist/dev/atr")
        ),
        mock.patch.object(
            keys_writer.util, "svn_publish_internal_url", return_value="https://svn.example/dist/dev/atr/alpha"
        ),
        mock.patch.object(keys_writer.svn, "publish_file", new_callable=mock.AsyncMock),
    ):
        published = await writer._publish_keys_to_svn(committee, None)

    assert unconfigured.result_or_raise() is keys_writer.datatypes.KeysPublish.SVN_NOT_CONFIGURED
    assert published.result_or_raise() is keys_writer.datatypes.KeysPublish.PUBLISHED


@pytest.mark.asyncio
async def test_publish_keys_to_svn_puts_keys_url() -> None:
    writer, _write, _write_as = _make_foundation_committer_with_audit(MockData(None, committees_after_commit={}))
    committee = _committee("alpha", [])
    with (
        mock.patch.object(
            keys_writer.config, "get", return_value=SimpleNamespace(SVN_PUBLISH_URL="https://svn.example/dist/dev/atr")
        ),
        mock.patch.object(
            keys_writer.util, "svn_publish_internal_url", return_value="https://svn.example/dist/dev/atr/alpha"
        ),
        mock.patch.object(keys_writer.svn, "publish_file", new_callable=mock.AsyncMock) as publish_file,
    ):
        result = await writer._publish_keys_to_svn(committee, None)

    publish_file.assert_awaited_once()
    assert publish_file.call_args.args[1] == "https://svn.example/dist/dev/atr/alpha/KEYS"
    assert result.ok


@pytest.mark.asyncio
async def test_publish_keys_to_svn_skips_when_automation_disabled() -> None:
    writer, _write, _write_as = _make_foundation_committer_with_audit(MockData(None, committees_after_commit={}))
    committee = _committee("alpha", [], keys_mode=keys_writer.sql.KeysMode.MANUAL)
    with (
        mock.patch.object(
            keys_writer.config, "get", return_value=SimpleNamespace(SVN_PUBLISH_URL="https://svn.example/dist/dev/atr")
        ),
        mock.patch.object(keys_writer.svn, "publish_file", new_callable=mock.AsyncMock) as publish_file,
    ):
        result = await writer._publish_keys_to_svn(committee, None)

    publish_file.assert_not_awaited()
    assert result.result_or_raise() is keys_writer.datatypes.KeysPublish.AUTOMATION_DISABLED


@pytest.mark.asyncio
async def test_publish_keys_to_svn_publishes_in_manual_mode_on_demand() -> None:
    writer, _write, _write_as = _make_foundation_committer_with_audit(MockData(None, committees_after_commit={}))
    committee = _committee("alpha", [], keys_mode=keys_writer.sql.KeysMode.MANUAL)
    with (
        mock.patch.object(
            keys_writer.config, "get", return_value=SimpleNamespace(SVN_PUBLISH_URL="https://svn.example/dist/dev/atr")
        ),
        mock.patch.object(keys_writer.svn, "publish_file", new_callable=mock.AsyncMock) as publish_file,
    ):
        result = await writer._publish_keys_to_svn(committee, None, on_demand=True)

    publish_file.assert_awaited_once()
    assert result.result_or_raise() is keys_writer.datatypes.KeysPublish.PUBLISHED


@pytest.mark.asyncio
async def test_publish_keys_to_svn_never_publishes_in_reflect_mode_even_on_demand() -> None:
    writer, _write, _write_as = _make_foundation_committer_with_audit(MockData(None, committees_after_commit={}))
    committee = _committee("alpha", [], keys_mode=keys_writer.sql.KeysMode.REFLECT)
    with (
        mock.patch.object(
            keys_writer.config, "get", return_value=SimpleNamespace(SVN_PUBLISH_URL="https://svn.example/dist/dev/atr")
        ),
        mock.patch.object(keys_writer.svn, "publish_file", new_callable=mock.AsyncMock) as publish_file,
    ):
        result = await writer._publish_keys_to_svn(committee, None, on_demand=True)

    publish_file.assert_not_awaited()
    assert result.result_or_raise() is keys_writer.datatypes.KeysPublish.AUTOMATION_DISABLED


@pytest.mark.asyncio
async def test_set_keys_mode_persists_and_audits(sqlite_data):
    sqlite_data.add(keys_writer.sql.Committee(key="alpha"))
    await sqlite_data.commit()
    writer, write_as = _make_committee_member(sqlite_data, "alpha")

    changed = await writer.set_keys_mode(keys_writer.sql.KeysMode.MANUAL)
    unchanged = await writer.set_keys_mode(keys_writer.sql.KeysMode.MANUAL)

    committee = await sqlite_data.committee(key="alpha").get()
    assert (changed, unchanged) == (True, False)
    assert (committee is not None) and (committee.keys_mode is keys_writer.sql.KeysMode.MANUAL)
    write_as.append_to_audit_log.assert_called_once()


def test_set_keys_mode_requires_membership() -> None:
    authorisation = SimpleNamespace(asf_uid="alice", is_member_of=lambda _key: False)
    write = storage.Write(authorisation, mock.MagicMock())

    oc = write.as_committee_member_outcome("alpha")

    error = oc.error_or_none()
    assert isinstance(error, storage.AccessError)
    assert error.status == 403


def test_signing_key_rows_selects_the_certificate_matching_the_row() -> None:
    block = pgp_fixtures.two_certificate_block(
        pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC, pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC
    )

    rows = keys_writer._signing_key_rows(pgp_fixtures.REVOKED_SUBKEY_PRIMARY_FINGERPRINT, block)

    assert rows is not None
    assert {row["fingerprint"] for row in rows if row["is_primary"]} == {
        pgp_fixtures.REVOKED_SUBKEY_PRIMARY_FINGERPRINT
    }
    assert keys_writer._signing_key_rows("0" * 40, block) is None


@pytest.mark.asyncio
async def test_sync_committees_for_keys_returns_publications():
    data = MockData(None, committees_after_commit={})
    writer, _write, _write_as = _make_foundation_committer_with_audit(data)
    link_rows = mock.MagicMock()
    link_rows.scalars.return_value.all.return_value = ["beta", "alpha"]
    data.execute.return_value = link_rows
    disabled = outcome.Result(keys_writer.datatypes.KeysPublish.AUTOMATION_DISABLED)
    published = outcome.Result(keys_writer.datatypes.KeysPublish.PUBLISHED)

    with (
        mock.patch.object(
            writer,
            "_sync_committee_keys_file",
            new=mock.AsyncMock(side_effect=[(None, disabled), ("alpha/KEYS", published)]),
        ) as sync_file,
        mock.patch.object(writer, "_recheck_committee_drafts", new=mock.AsyncMock()) as recheck,
    ):
        publications = await writer._FoundationCommitter__sync_committees_for_keys(["fp1"])

    assert publications == {"alpha": disabled, "beta": published}
    assert sync_file.await_args_list == [mock.call("alpha"), mock.call("beta")]
    recheck.assert_awaited_once_with("alpha", "beta")


@pytest.mark.asyncio
async def test_update_committee_associations_removal_publishes_empty_keys_file():
    owned_key = SimpleNamespace(fingerprint="fp1", committees=[SimpleNamespace(key="alpha")])
    data = MockData(
        owned_key,
        committees_after_commit={"alpha": _committee("alpha", [])},
    )
    writer, write, write_as = _make_foundation_committer_with_audit(data)

    publish = mock.AsyncMock(return_value=outcome.Result(datatypes.KeysPublish.PUBLISHED))
    with mock.patch.object(writer, "_publish_keys_to_svn", publish):
        update = await writer.update_committee_associations("fp1", [])

    assert update.added == set()
    assert update.removed == {"alpha"}
    publish.assert_awaited_once()
    assert publish.await_args.args[1] is None
    assert write.as_committee_participant.call_count == 0
    data.begin_immediate.assert_awaited_once()
    data.commit.assert_awaited_once()
    write_as.append_to_audit_log.assert_called_once()
    audit_kwargs = write_as.append_to_audit_log.call_args.kwargs
    assert audit_kwargs["action"] == "key_update_committee_associations"
    assert audit_kwargs["fingerprint"] == "fp1"
    assert audit_kwargs["committees_added"] == []
    assert audit_kwargs["committees_removed"] == ["alpha"]


@pytest.mark.asyncio
async def test_update_committee_associations_removal_republishes_remaining_keys():
    owned_key = SimpleNamespace(fingerprint="fp1", committees=[SimpleNamespace(key="alpha")])
    remaining_key = _public_key(_ALPHA_FINGERPRINT, ascii_armored_key=_ALPHA_BLOCK)
    data = MockData(
        owned_key,
        committees_after_commit={"alpha": _committee("alpha", [remaining_key])},
    )
    writer, write = _make_foundation_committer(data)

    publish = mock.AsyncMock(return_value=outcome.Result(datatypes.KeysPublish.PUBLISHED))
    with mock.patch.object(writer, "_publish_keys_to_svn", publish):
        update = await writer.update_committee_associations("fp1", [])

    assert update.added == set()
    assert update.removed == {"alpha"}
    publish.assert_awaited_once()
    content = publish.await_args.args[1]
    assert remaining_key.fingerprint.upper() in content
    assert "Signing keys for the alpha committee" in content
    assert write.as_committee_participant.call_count == 0


def _committee(
    key: str,
    signing_certificates: list[object],
    *,
    is_podling: bool = False,
    keys_mode: object = keys_writer.sql.KeysMode.AUTOMATIC,
):
    return SimpleNamespace(
        key=key,
        is_podling=is_podling,
        signing_certificates=signing_certificates,
        keys_mode=keys_mode,
    )


def _generated_public_key(user_id: str, created: datetime.datetime, rsa_bits: int | None = None) -> str:
    key_type = (
        keys_writer.openpgp.composed.KeyType.ed25519_legacy()
        if (rsa_bits is None)
        else keys_writer.openpgp.composed.KeyType.rsa(rsa_bits)
    )
    params = (
        keys_writer.openpgp.composed.SecretKeyParamsBuilder()
        .key_type(key_type)
        .can_sign(True)
        .can_certify(True)
        .primary_user_id(user_id)
        .created_at(int(created.timestamp()))
    )
    return params.generate().to_public_key().to_armored()


def _make_committee_member(data, committee_key: str):
    write = mock.MagicMock()
    write.authorisation.asf_uid = "alice"
    write_as = mock.MagicMock()
    return keys_writer.CommitteeMember(write, write_as, data, committee_key), write_as


def _make_foundation_admin(data: MockData, committee_key: str):
    write = mock.MagicMock()
    write.authorisation.asf_uid = "alice"
    write_as = mock.MagicMock()
    return keys_writer.FoundationAdmin(write, write_as, data, committee_key), write_as


def _make_foundation_committer(data: MockData):
    writer, write, _write_as = _make_foundation_committer_with_audit(data)
    return writer, write


def _make_foundation_committer_with_audit(data: MockData, asf_uid: str = "alice"):
    write = mock.MagicMock()
    write.authorisation.asf_uid = asf_uid
    write.as_committee_participant = mock.MagicMock()
    write_as = mock.MagicMock()
    return keys_writer.FoundationCommitter(write, write_as, data), write, write_as


def _parsed_key(armored: str) -> keys_writer.datatypes.Key:
    key, _ = keys_writer.openpgp.composed.SignedPublicKey.from_armor(armored)
    model = _signing_certificate(key.fingerprint.lower(), apache_uid=None, armored=armored)
    return keys_writer.datatypes.Key(
        status=keys_writer.datatypes.KeyStatus.PARSED, key_model=model, input=pgp._dearmored(armored)
    )


def _playwright_test_key_text() -> str:
    key_path = (
        pathlib.Path(__file__).resolve().parents[2] / "playwright" / "557F8D855DEF8BBE2DC5603B64C271BB87B7FE7B.asc"
    )
    return key_path.read_text(encoding="utf-8")


def _public_key(
    fingerprint: str,
    *,
    apache_uid: str = "bob",
    primary_declared_uid: str = "Bob <bob@example.org>",
    ascii_armored_key: str | None = None,
):
    if ascii_armored_key is None:
        ascii_armored_key = "-----BEGIN PGP PUBLIC KEY BLOCK-----\nbody\n-----END PGP PUBLIC KEY BLOCK-----\n"
    return SimpleNamespace(
        fingerprint=fingerprint,
        apache_uid=apache_uid,
        primary_declared_uid=primary_declared_uid,
        ascii_armored_key=ascii_armored_key,
    )


def _genesis_row(fingerprint: str, armored: str, actor: str) -> sql.KeyAttestable:
    _, additions = pgp.delta_fragments(frozenset(), pgp.certificate_placements(armored))
    return sql.KeyAttestable(
        fingerprint=fingerprint,
        seq=1,
        operation=sql.KeyOperation.REVISE,
        source="web:seed",
        additions=additions,
        updated=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        actor=actor,
        role=sql.KeyRole.USER,
    )


async def _seed_committee_key(data: db.Session, committee_key: str, fingerprint: str, armored: str) -> None:
    # These helpers back tests of ATR-managed key operations, so the committee is not in reflect mode
    data.add(keys_writer.sql.Committee(key=committee_key, keys_mode=keys_writer.sql.KeysMode.AUTOMATIC))
    data.add(_signing_certificate(fingerprint, apache_uid="alice", armored=armored))
    data.add(_genesis_row(fingerprint, armored, "alice"))
    await data.commit()
    data.add(keys_writer.sql.KeyLink(committee_key=committee_key, key_fingerprint=fingerprint))
    await data.commit()


def _signing_certificate(
    fingerprint: str, apache_uid: str | None, armored: str | None = None
) -> keys_writer.sql.SigningCertificate:
    return keys_writer.sql.SigningCertificate(
        fingerprint=fingerprint,
        latest_self_signature=None,
        primary_declared_uid="Alice <alice@example.org>",
        secondary_declared_uids=[],
        apache_uid=apache_uid,
        ascii_armored_key=armored or "-----BEGIN PGP PUBLIC KEY BLOCK-----\nbody\n-----END PGP PUBLIC KEY BLOCK-----\n",
    )


def _signing_key_facts(
    fingerprint: str, *, algorithm: str, length_bits: int, can_sign: bool, revoked: bool
) -> pgp.SigningKeyFacts:
    return pgp.SigningKeyFacts(
        fingerprint=fingerprint,
        key_id=fingerprint,
        is_primary=False,
        algorithm=algorithm,
        length_bits=length_bits,
        created=datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC),
        expires=None,
        revoked=revoked,
        can_sign=can_sign,
    )


def test_source_string_forms_and_failures():
    assert keys_writer._source_string(datatypes.KeySource.WEB) == "web:req-1"
    assert keys_writer._source_string(datatypes.KeySource.API) == "api:req-1"
    assert keys_writer._source_string(datatypes.KeySource.DOWNLOADS, "alpha") == "downloads:alpha/KEYS"
    with pytest.raises(ValueError, match="names a committee"):
        keys_writer._source_string(datatypes.KeySource.DOWNLOADS)
    log.clear_context()
    with pytest.raises(ValueError, match="request id"):
        keys_writer._source_string(datatypes.KeySource.WEB)


@pytest.mark.asyncio
async def test_unchanged_observation_of_an_over_limit_head_is_not_refused(sqlite_data, monkeypatch):
    writer, _write, _write_as = _make_foundation_committer_with_audit(sqlite_data)
    key = _parsed_key(_ALPHA_BLOCK)
    key.key_model.apache_uid = "alice"
    await writer._FoundationCommitter__database_add_model(key, "web:req-1")
    monkeypatch.setattr(keys_writer, "_MAX_CERTIFICATE_BYTES", 16)
    again = _parsed_key(_ALPHA_BLOCK)
    again.key_model.apache_uid = "alice"

    result, _publications = await writer._FoundationCommitter__database_add_model(again, "web:req-2")

    assert result.result_or_raise().status == datatypes.KeyStatus.PARSED


def test_resolved_apache_uid_prefers_stability_then_existence_then_map():
    lookup = cache.EmailUidLookup.from_plain({"person@example.com": "mapped", "alias@apache.org": "aliased"})
    users = frozenset({"real"})
    uids = ["A <ghost@apache.org>", "B <real@apache.org>", "C <person@example.com>"]
    assert keys_writer._resolved_apache_uid(uids, "ghost", users, lookup) == ("ghost", "stable")
    assert keys_writer._resolved_apache_uid(uids, None, users, lookup) == ("real", "apache-uid")
    assert keys_writer._resolved_apache_uid(["C <person@example.com>"], None, users, lookup) == ("mapped", "ldap-map")
    assert keys_writer._resolved_apache_uid(["E <alias@apache.org>"], None, users, lookup) == ("aliased", "ldap-map")
    assert keys_writer._resolved_apache_uid(["D <other@example.com>"], "gone", users, lookup) == (None, "none")


@pytest.mark.asyncio
async def test_revise_prefers_the_existing_apache_uid_over_the_upload_candidate(sqlite_data):
    full = pgp_fixtures.REVOKED_SUBKEY_PUBLIC_KEY_ASC
    fingerprint = pgp_fixtures.REVOKED_SUBKEY_PRIMARY_FINGERPRINT
    stripped = pgp_fixtures.block_without_signature_type(full, 0x28)
    await _seed_committee_key(sqlite_data, "alpha", fingerprint, stripped)
    writer, _write, _write_as = _make_foundation_committer_with_audit(sqlite_data)
    key = _parsed_key(full)
    key.key_model.apache_uid = "other"

    result, _publications = await writer._FoundationCommitter__database_add_model(key, "web:req-2")

    outcome_key = result.result_or_raise()
    assert outcome_key.status == datatypes.KeyStatus.REFRESHED
    assert outcome_key.key_model.apache_uid == "alice"
    stored = await sqlite_data.signing_certificate(fingerprint=fingerprint).get()
    assert stored is not None
    assert stored.apache_uid == "alice"


@pytest.mark.asyncio
async def test_single_add_refuses_an_unvetted_candidate_for_a_new_certificate(sqlite_data):
    writer, _write, _write_as = _make_foundation_committer_with_audit(sqlite_data)
    key = _parsed_key(_ALPHA_BLOCK)
    key.key_model.apache_uid = "ghost"

    with pytest.raises(datatypes.UnknownApacheUidError):
        await writer._FoundationCommitter__database_add_model(key, "web:req-1")

    assert (await sqlite_data.signing_certificate(fingerprint=_ALPHA_FINGERPRINT).get()) is None
    assert await sqlite_data.key_attestable(fingerprint=_ALPHA_FINGERPRINT).all() == []
    retry = _parsed_key(_ALPHA_BLOCK)
    retry.key_model.apache_uid = "alice"
    result, _publications = await writer._FoundationCommitter__database_add_model(retry, "web:req-2")
    assert result.result_or_raise().status == datatypes.KeyStatus.INSERTED
