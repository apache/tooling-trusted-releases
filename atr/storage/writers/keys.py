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

# TODO: Always raise and catch AccessError

# Removing this will cause circular imports
from __future__ import annotations

import asyncio
import dataclasses
import datetime
import pathlib
import shutil
import tempfile
import textwrap
from typing import Final, NoReturn

import aiofiles
import aiofiles.os
import openpgp
import sqlalchemy.dialects.sqlite as sqlite
import sqlmodel

import atr.cache as cache
import atr.config as config
import atr.constants as constants
import atr.construct as construct
import atr.db as db
import atr.log as log
import atr.models.basic as basic
import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths
import atr.pgp as pgp
import atr.principal as principal
import atr.storage as storage
import atr.storage.datatypes as datatypes
import atr.storage.outcome as outcome
import atr.svn as svn
import atr.tasks as tasks
import atr.user as user
import atr.util as util

_ALGORITHM_NAMES: Final[dict[int, str]] = {
    1: "RSA",
    2: "RSA",
    3: "RSA",
    16: "Elgamal",
    17: "DSA",
    18: "ECDH",
    19: "ECDSA",
    20: "Elgamal",
    21: "Diffie-Hellman",
    22: "EdDSA",
    25: "X25519",
    26: "X448",
    27: "Ed25519",
    28: "Ed448",
}
_APPROVED_KEY_ALGORITHMS: Final = frozenset({1, 3, 19, 22, 27})
_EC_MINIMUM_BITS: Final = 255
_KEY_AUDIT_ACTIONS: Final = (
    (datatypes.KeyStatus.RESTORED, "key_undelete"),
    (datatypes.KeyStatus.INSERTED, "key_insert"),
    (datatypes.KeyStatus.REFRESHED, "key_refresh"),
    (datatypes.KeyStatus.LINKED, "key_associate_committee"),
)
_MAX_ARMOR_BLOCKS_PER_REQUEST: Final = 256
_MAX_CERTIFICATE_BYTES: Final = 4 * 1024 * 1024
_MAX_CERTIFICATE_PLACEMENTS: Final = 16384
_MAX_CERTIFICATES_PER_REQUEST: Final = 512
_MAX_PACKETS_PER_REQUEST: Final = 32768
_POINTER_SOURCE_SCHEMES: Final = frozenset({"archive", "svn"})
_RSA_ALGORITHMS: Final = frozenset({1, 3})
_RSA_MINIMUM_BITS: Final = 4096


def _algorithm_id(name: str) -> int:
    if algorithm_id := pgp.ALGORITHM_IDS.get(name):
        return algorithm_id
    raise ValueError(f"Unsupported OpenPGP key algorithm: {name}")


def _algorithm_name(algorithm: int) -> str:
    return _ALGORITHM_NAMES.get(algorithm, str(algorithm))


def _key_length(key: openpgp.composed.SignedPublicKey) -> int:
    bits = pgp.public_params_bits(key.public_params)
    if bits is None:
        raise ValueError(f"Key size is not available for algorithm {key.public_key_algorithm}")
    return bits


def _block_downgrade_reason(fingerprint: str, stored_block: str, incoming_block: str) -> str | None:
    # Self-signatures are append-only, so a re-upload may add declarations but must not roll the
    # effective state back: no revocation dropped, no regression to an older self-signature. A minimised
    # re-export keeps both and passes. A block we can't parse can't be judged, so allow it through
    try:
        stored_key = pgp.certificate_for_fingerprint(stored_block, fingerprint)
        incoming_key = pgp.certificate_for_fingerprint(incoming_block, fingerprint)
    except Exception:
        return None
    if (stored_key is None) or (incoming_key is None):
        return None
    dropped = pgp.revocations_dropped(stored_key, incoming_key)
    if dropped:
        return f"drops the revocation on {', '.join(sorted(dropped))}"
    stored_latest = pgp.latest_self_signature_created_at(stored_key)
    incoming_latest = pgp.latest_self_signature_created_at(incoming_key)
    if (stored_latest is not None) and ((incoming_latest is None) or (incoming_latest < stored_latest)):
        return "predates the latest stored self-signature"
    return None


def _deduplicate_keys(roes: list[datatypes.Key | Exception]) -> list[datatypes.Key | Exception]:
    groups: dict[str, list[datatypes.Key]] = {}
    for roe in roes:
        if isinstance(roe, datatypes.Key):
            groups.setdefault(roe.key_model.fingerprint, []).append(roe)
    deduplicated: list[datatypes.Key | Exception] = []
    seen: set[str] = set()
    for roe in roes:
        if not isinstance(roe, datatypes.Key):
            deduplicated.append(roe)
            continue
        fingerprint = roe.key_model.fingerprint
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        keys = groups[fingerprint]
        deduplicated.append(keys[0] if (len(keys) == 1) else _merged_key(keys))
    return deduplicated


def _merged_key(keys: list[datatypes.Key]) -> datatypes.Key | Exception:
    try:
        block = pgp.merge_certificate_blocks([key.key_model.ascii_armored_key for key in keys])
    except ValueError as e:
        return e
    merged = keys[0]
    merged.key_model.ascii_armored_key = block
    merged.key_model.apache_uid = next((key.key_model.apache_uid for key in keys if key.key_model.apache_uid), None)
    merged.member_ids = sorted({member_id for key in keys for member_id in key.member_ids})
    merged.input = b"".join(key.input for key in keys if key.input is not None) or None
    return merged


def _signing_key_rows(certificate_fingerprint: str, block: str | bytes) -> list[dict] | None:
    """The SigningKey rows a certificate's block describes, or None if the block is for another key."""
    if isinstance(block, bytes):
        block = block.decode("utf-8", errors="replace")
    key = pgp.certificate_for_fingerprint(block, certificate_fingerprint)
    if key is None:
        return None
    return [
        {
            "fingerprint": facts.fingerprint,
            "certificate_fingerprint": certificate_fingerprint.lower(),
            "is_primary": facts.is_primary,
            "key_id": facts.key_id,
            "algorithm": _algorithm_id(facts.algorithm),
            "length": facts.length_bits or 0,
            "created": facts.created,
            "expires": facts.expires,
            "revoked": facts.revoked,
            "can_sign": facts.can_sign,
        }
        for facts in pgp.signing_key_facts(key)
    ]


def _resolved_apache_uid(
    uids: list[str], current: str | None, users: frozenset[str], lookup: cache.EmailUidLookup
) -> tuple[str | None, str]:
    local_parts = []
    emails = []
    for uid in uids:
        email = util.email_from_uid(uid)
        if not email:
            continue
        if email.endswith("@apache.org"):
            local_parts.append(email.removesuffix("@apache.org"))
        emails.append(email)
    mapped = [value for value in (lookup.get(email) for email in emails) if value]
    if (current is not None) and ((current in local_parts) or (current in mapped)):
        return current, "stable"
    for part in local_parts:
        if part in users:
            return part, "apache-uid"
    for value in mapped:
        return value, "ldap-map"
    return None, "none"


def _source_string(source: datatypes.KeySource, committee_key: str | None = None, *, svn_path: str = "KEYS") -> str:
    match source:
        case datatypes.KeySource.API | datatypes.KeySource.WEB:
            request_id = log.get_request_id()
            if not request_id:
                raise ValueError(f"A {source.value} source needs a request id")
            return f"{source.value}:{request_id}"
        case datatypes.KeySource.DOWNLOADS:
            if not committee_key:
                raise ValueError("A downloads source names a committee")
            return f"downloads:{committee_key}/KEYS"
        case datatypes.KeySource.SVN:
            if not committee_key:
                raise ValueError("An svn source names a committee")
            return f"svn:{committee_key}/{svn_path}"


@dataclasses.dataclass(frozen=True)
class _ReflectionPlan:
    to_flag: frozenset[str]
    to_remove: frozenset[str]
    to_clear: frozenset[str]


def _reflection_plan(
    present: frozenset[str], linked: frozenset[str], in_use: frozenset[str], flagged: frozenset[str]
) -> _ReflectionPlan:
    # present: certificates the committee's SVN KEYS file holds. linked: certificates the committee
    # has in ATR now. in_use: linked certificates that have signed catalogued artifacts. flagged:
    # linked certificates already carrying the "removed in SVN but kept" mark. A certificate gone
    # from SVN is dropped unless it's in use, in which case it stays and is flagged instead; a
    # certificate back in SVN (or one we're dropping) shouldn't keep its flag.
    absent = linked - present
    to_remove = absent - in_use
    to_flag = (absent & in_use) - flagged
    to_clear = flagged & present
    return _ReflectionPlan(to_flag=frozenset(to_flag), to_remove=frozenset(to_remove), to_clear=frozenset(to_clear))


async def _sync_signing_keys(data: db.Session, certificates: list[sql.SigningCertificate]) -> None:
    """Bring each certificate's SigningKey rows into line with the block it holds"""
    rows = []
    for certificate in certificates:
        try:
            derived = _signing_key_rows(certificate.fingerprint, certificate.ascii_armored_key)
        except Exception as e:
            log.warning(f"Could not derive signing keys for {certificate.fingerprint}: {e}")
            continue
        if derived is None:
            # The block belongs to another key, so anything derived from it would describe that one
            log.warning(f"Stored block for {certificate.fingerprint} holds another key, skipping")
            continue
        rows.extend(derived)
    if not rows:
        return
    statement = sqlite.insert(sql.SigningKey)
    # A refreshed block can move expiry, revoke a subkey, or add one, so every column is rewritten.
    # Subkeys which have disappeared keep their row, since an artifact may still be attributed to one
    await data.execute(
        statement.on_conflict_do_update(
            index_elements=["fingerprint"],
            set_={
                "certificate_fingerprint": statement.excluded.certificate_fingerprint,
                "is_primary": statement.excluded.is_primary,
                "key_id": statement.excluded.key_id,
                "algorithm": statement.excluded.algorithm,
                "length": statement.excluded.length,
                "created": statement.excluded.created,
                "expires": statement.excluded.expires,
                "revoked": statement.excluded.revoked,
                "can_sign": statement.excluded.can_sign,
            },
        ),
        rows,
    )


class GeneralPublic:
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsGeneralPublic,
        data: db.Session,
    ):
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        self.__asf_uid = write.authorisation.asf_uid


class FoundationCommitter(GeneralPublic):
    def __init__(self, write: storage.Write, write_as: storage.WriteAsFoundationCommitter, data: db.Session):
        super().__init__(write, write_as, data)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid

        # Specific to this module
        self.__email_lookup_cache: cache.EmailUidLookup | None = None
        self.__key_block_models_cache = {}
        self.__users_cache: frozenset[str] | None = None

    async def _reflect_locked_committees(self, committee_keys: set[str]) -> list[str]:
        # Which of the given committees have handed KEYS management to SVN, so ATR must stay read-only
        locked: list[str] = []
        for committee_key in sorted(committee_keys):
            committee = await self.__data.committee(key=committee_key).get()
            if (committee is not None) and (committee.keys_mode is sql.KeysMode.REFLECT):
                locked.append(committee_key)
        return locked

    async def delete_key(self, fingerprint: str, source: datatypes.KeySource) -> outcome.Outcome[datatypes.KeyDeletion]:
        source_string = _source_string(source)
        try:
            await self.__data.begin_immediate()
            key = await self.__data.signing_certificate(
                fingerprint=fingerprint,
                apache_uid=self.__asf_uid,
                _committees=True,
            ).demand(storage.AccessError(f"Key not found: {fingerprint}", status=404))
            affected_committee_keys = {committee.key for committee in key.committees}
            reflect_locked = sorted(c.key for c in key.committees if c.keys_mode is sql.KeysMode.REFLECT)
            if reflect_locked:
                raise storage.AccessError(
                    f"This key is managed in SVN for {util.conjunction(reflect_locked)} (reflect mode); "
                    "delete it in SVN, not in ATR",
                    status=409,
                )
            await self._delete_certificate(key, source_string)
            await self.__data.commit()
            self.__write_as.append_to_audit_log(
                action="key_delete",
                asf_uid=self.__asf_uid,
                fingerprint=key.fingerprint,
                committee_keys=[k for k in sorted(affected_committee_keys)],
            )
            publications: dict[str, outcome.Outcome[datatypes.KeysPublish]] = {}
            for committee_key in sorted(affected_committee_keys):
                _, publication = await self._sync_committee_keys_file(committee_key)
                publications[committee_key] = publication
            await self._recheck_committee_drafts(*affected_committee_keys)
            return outcome.Result(datatypes.KeyDeletion(key=key, publications=publications))
        except Exception as e:
            return outcome.Error(e)

    async def ensure_stored_one(
        self, key_file_text: str, source: datatypes.KeySource
    ) -> tuple[outcome.Outcome[datatypes.Key], dict[str, outcome.Outcome[datatypes.KeysPublish]]]:
        return await self.__ensure_one(key_file_text, _source_string(source), associate=False)

    def public_key_model(
        self,
        key: openpgp.composed.SignedPublicKey,
        ldap_data: cache.EmailUidLookup,
        original_key_block: str | None = None,
    ) -> sql.SigningCertificate:
        # Use the original key block if available
        ascii_armored = original_key_block if original_key_block else key.to_armored()
        uids = pgp.user_id_texts(ascii_armored)
        asf_uid = self.__uids_asf_uid(uids, ldap_data)
        if not uids:
            raise ValueError("No UIDs found in key")

        return sql.SigningCertificate(
            fingerprint=key.fingerprint.lower(),
            latest_self_signature=pgp.latest_self_signature_created_at(key),
            primary_declared_uid=uids[0],
            secondary_declared_uids=uids[1:],
            apache_uid=asf_uid,
            ascii_armored_key=ascii_armored,
        )

    async def keys_file_text(self, committee_key: str) -> str:
        committee = await self.__data.committee(key=committee_key, _signing_certificates=True).demand(
            storage.AccessError(f"Committee not found: {committee_key}", status=404)
        )
        return await self._keys_file_text(committee)

    async def _delete_certificate(self, certificate: sql.SigningCertificate, source: str) -> None:
        seq, state = await self.__certificate_chain(certificate.fingerprint, certificate)
        self._append_certificate_row(
            certificate.fingerprint, seq + 1, sql.KeyOperation.DELETE, source, None, state, state
        )
        certificate.deleted = datetime.datetime.now(datetime.UTC)

    async def _keys_file_text(self, committee: sql.Committee) -> str:
        if not committee.signing_certificates:
            raise storage.AccessError(f"No keys found for committee {committee.key} to generate KEYS file.", status=404)

        sorted_keys = sorted(committee.signing_certificates, key=lambda k: k.fingerprint)

        keys_content_list = []
        for key in sorted_keys:
            apache_uid = key.apache_uid.lower() if key.apache_uid else None
            # TODO: What if there is no email?
            email = util.email_from_uid(key.primary_declared_uid or "") or ""
            comments = []
            comments.append(f"Comment: {key.fingerprint.upper()}")
            if (apache_uid is None) or (email == f"{apache_uid}@apache.org"):
                comments.append(f"Comment: {email}")
            else:
                comments.append(f"Comment: {email} ({apache_uid})")
            comment_lines = "\n".join(comments)
            armored_key = key.ascii_armored_key
            # Use the Sequoia format
            # -----BEGIN PGP PUBLIC KEY BLOCK-----
            # Comment: C46D 6658 489D DE09 CE93  8AF8 7B6A 6401 BF99 B4A3
            # Comment: Redacted Name (CODE SIGNING KEY) <redacted@apache.org>
            #
            # [...]
            if isinstance(armored_key, bytes):
                # TODO: This should not happen, but it does
                armored_key = armored_key.decode("utf-8", errors="replace")
            try:
                armored_key = pgp.certificate_rearmored(armored_key)
            except ValueError as e:
                raise ValueError(f"Cannot armor certificate {key.fingerprint}: {e}") from e
            armored_key = armored_key.replace("BLOCK-----", "BLOCK-----\n" + comment_lines, 1)
            keys_content_list.append(armored_key)

        key_blocks_str = "\n\n\n".join(keys_content_list) + "\n"
        key_count_for_header = len(committee.signing_certificates)

        return await self.__keys_file_format(
            committee_key=committee.key,
            key_count_for_header=key_count_for_header,
            key_blocks_str=key_blocks_str,
        )

    async def _recheck_committee_drafts(self, *committee_keys: str) -> None:
        # A KEYS change only invalidates signature checks, so we limit the re-queue to .asc files
        affected = {committee_key for committee_key in committee_keys if committee_key}
        if not affected:
            return
        drafts = await self.__data.release(
            phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
            _committee=True,
        ).all()
        for draft in drafts:
            committee = draft.project.committee
            if (committee is None) or (committee.key not in affected):
                continue
            if not draft.latest_revision_number:
                continue
            await tasks.draft_checks(
                self.__asf_uid,
                draft.safe_project_key,
                draft.safe_version_key,
                draft.safe_latest_revision_number,
                suffix_filter=[".asc", ".ntb"],
            )

    async def _revise_certificate(self, key: datatypes.Key, source: str) -> datatypes.KeyStatus:
        fingerprint = key.key_model.fingerprint
        existing = await self.__data.signing_certificate(fingerprint=fingerprint, deleted=db.NOT_SET).get()
        seq, previous = await self.__certificate_chain(fingerprint, existing)
        blocks = [pgp.certificate_block(previous)] if previous else []
        block = pgp.merge_certificate_blocks([*blocks, key.key_model.ascii_armored_key])
        result = pgp.certificate_placements(block)
        changed = result != previous
        if changed and ((len(block) > _MAX_CERTIFICATE_BYTES) or (len(result) > _MAX_CERTIFICATE_PLACEMENTS)):
            raise ValueError(f"Key {fingerprint} would exceed the size admitted for a certificate")
        apache_uid = existing.apache_uid if (existing is not None) else None
        if changed or (existing is None):
            users = await self.__user_uids()
            resolved, _branch = _resolved_apache_uid(pgp.user_id_texts(block), apache_uid, users, self.__email_lookup())
            candidate = key.key_model.apache_uid
            if existing is not None:
                apache_uid = resolved or existing.apache_uid
            elif candidate and ((candidate in users) or (candidate == self.__asf_uid)):
                apache_uid = resolved or candidate
            else:
                apache_uid = resolved
        key.key_model.apache_uid = apache_uid
        head = self.__head_model(fingerprint, block, apache_uid)
        if changed:
            raw = None if (source.partition(":")[0] in _POINTER_SOURCE_SCHEMES) else key.input
            seq = self._append_certificate_row(
                fingerprint, seq + 1, sql.KeyOperation.REVISE, source, raw, previous, result
            )
        status = datatypes.KeyStatus.REFRESHED if changed else datatypes.KeyStatus.PARSED
        if existing is None:
            existing = head
            self.__data.add(existing)
            status = datatypes.KeyStatus.INSERTED
        elif changed:
            existing.ascii_armored_key = head.ascii_armored_key
            existing.latest_self_signature = head.latest_self_signature
            existing.primary_declared_uid = head.primary_declared_uid
            existing.secondary_declared_uids = head.secondary_declared_uids
            existing.apache_uid = head.apache_uid
        # An artifact points at the SigningKey which signed it, so these rows must exist before an
        # artifact can be attributed
        if changed or (status == datatypes.KeyStatus.INSERTED):
            await _sync_signing_keys(self.__data, [existing])
        if existing.deleted is not None:
            self._append_certificate_row(fingerprint, seq + 1, sql.KeyOperation.RESTORE, source, None, result, result)
            existing.deleted = None
            status = datatypes.KeyStatus.INSERTED | datatypes.KeyStatus.RESTORED
        return status

    async def _publish_keys_to_svn(
        self, committee: sql.Committee, content: str | None, on_demand: bool = False
    ) -> outcome.Outcome[datatypes.KeysPublish]:
        # Reflect mode never pushes: SVN owns the file. Manual mode pushes only on an explicit
        # regenerate or upload (on_demand), not as a side effect of an automatic key change.
        if committee.keys_mode is sql.KeysMode.REFLECT:
            return outcome.Result(datatypes.KeysPublish.AUTOMATION_DISABLED)
        if (not on_demand) and (committee.keys_mode is not sql.KeysMode.AUTOMATIC):
            return outcome.Result(datatypes.KeysPublish.AUTOMATION_DISABLED)
        if not config.get().SVN_PUBLISH_URL:
            return outcome.Result(datatypes.KeysPublish.SVN_NOT_CONFIGURED)
        target_url = util.svn_publish_internal_url(committee, None) + "/KEYS"
        temp_dir: str | None = None
        source = pathlib.Path("/dev/null")
        try:
            if content is not None:
                temp_dir = await asyncio.to_thread(tempfile.mkdtemp, dir=paths.get_tmp_dir())
                source = pathlib.Path(temp_dir) / "KEYS"
                await asyncio.to_thread(source.write_text, content, encoding="utf-8")
            await svn.publish_file(source, target_url, self.__asf_uid, f"Publish KEYS for {committee.key} via ATR")
        except svn.CommandExecutionError as e:
            log.warning(f"Failed to publish KEYS to SVN for committee {committee.key}: {svn.error_message(e)}")
            return outcome.Error(RuntimeError(svn.error_message(e)))
        except Exception as e:
            log.warning(f"Failed to publish KEYS to SVN for committee {committee.key}: {e}")
            return outcome.Error(e)
        finally:
            if temp_dir is not None:
                await asyncio.to_thread(shutil.rmtree, temp_dir, ignore_errors=True)
        return outcome.Result(datatypes.KeysPublish.PUBLISHED)

    async def _sync_committee_keys_file(
        self, committee_key: str, on_demand: bool = False
    ) -> tuple[int, outcome.Outcome[datatypes.KeysPublish]]:
        committee = await self.__data.committee(key=committee_key, _signing_certificates=True).demand(
            storage.AccessError(f"Committee not found: {committee_key}", status=404)
        )

        if not committee.signing_certificates:
            # We use an empty file for no KEYS in SVN
            svn_outcome = await self._publish_keys_to_svn(committee, None, on_demand=on_demand)
            return 0, svn_outcome

        full_keys_file_content = await self._keys_file_text(committee)
        svn_outcome = await self._publish_keys_to_svn(committee, full_keys_file_content, on_demand=on_demand)
        return len(committee.signing_certificates), svn_outcome

    async def test_user_delete_all(self, test_uid: str) -> outcome.Outcome[int]:
        """Delete all OpenPGP keys and their links for a test user."""
        if not config.is_test_mode():
            return outcome.Error(storage.AccessError("Test key deletion not enabled", status=403))

        try:
            test_user_keys = await self.__data.signing_certificate(
                apache_uid=test_uid, deleted=db.NOT_SET, _committees=True
            ).all()

            deleted_count = 0
            deleted_fingerprints: list[str] = []
            for key in test_user_keys:
                # We must do this here otherwise SQLAlchemy does not know about the deletions
                key.committees.clear()
                await self.__data.flush()

                keylinks_query = sqlmodel.select(sql.KeyLink).where(sql.KeyLink.key_fingerprint == key.fingerprint)
                keylinks_result = await self.__data.execute(keylinks_query)
                keylinks = keylinks_result.all()
                for keylink_row in keylinks:
                    await self.__data.delete(keylink_row[0])

                await self.__data.delete(key)
                deleted_count += 1
                deleted_fingerprints.append(key.fingerprint)

            await self.__data.commit()
            if deleted_count > 0:
                self.__write_as.append_to_audit_log(
                    action="key_delete_all_for_test_user",
                    asf_uid=self.__asf_uid,
                    target_asf_uid=test_uid,
                    keys_deleted=deleted_count,
                    fingerprints=[f for f in sorted(deleted_fingerprints)],
                )
            return outcome.Result(deleted_count)
        except Exception as e:
            return outcome.Error(e)

    async def update_committee_associations(
        self,
        fingerprint: str,
        selected_committee_keys: list[str],
    ) -> datatypes.KeyAssociationUpdate:
        via = sql.validate_instrumented_attribute

        key = await self.__data.signing_certificate(
            fingerprint=fingerprint,
            apache_uid=self.__asf_uid,
            _committees=True,
        ).get()
        if not key:
            raise storage.AccessError("Key not found or not owned by you", status=404)

        old_committee_keys = {c.key for c in key.committees}
        new_committee_keys = set(selected_committee_keys)
        to_add = new_committee_keys - old_committee_keys
        to_remove = old_committee_keys - new_committee_keys
        affected = to_add | to_remove

        if not affected:
            return datatypes.KeyAssociationUpdate(added=to_add, removed=to_remove, publications={})

        reflect_locked = await self._reflect_locked_committees(affected)
        if reflect_locked:
            raise storage.AccessError(
                f"KEYS for {util.conjunction(reflect_locked)} are managed in SVN; "
                "change the association in SVN, not in ATR",
                status=409,
            )

        for committee_key in sorted(to_add):
            self.__write.as_committee_participant(committee_key)

        await self.__data.begin_immediate()

        if to_add:
            link_values = [{"committee_key": ck, "key_fingerprint": fingerprint} for ck in to_add]
            await self.__data.execute(
                sqlite.insert(sql.KeyLink)
                .values(link_values)
                .on_conflict_do_nothing(index_elements=["committee_key", "key_fingerprint"])
            )

        if to_remove:
            await self.__data.execute(
                sqlmodel.delete(sql.KeyLink).where(
                    via(sql.KeyLink.key_fingerprint) == fingerprint,
                    via(sql.KeyLink.committee_key).in_(to_remove),
                )
            )

        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            action="key_update_committee_associations",
            asf_uid=self.__asf_uid,
            fingerprint=fingerprint,
            committees_added=[k for k in sorted(to_add)],
            committees_removed=[k for k in sorted(to_remove)],
        )

        publications: dict[str, outcome.Outcome[datatypes.KeysPublish]] = {}
        for committee_key in sorted(affected):
            _, publication = await self._sync_committee_keys_file(committee_key)
            publications[committee_key] = publication

        await self._recheck_committee_drafts(*affected)

        return datatypes.KeyAssociationUpdate(added=to_add, removed=to_remove, publications=publications)

    def _append_certificate_row(
        self,
        fingerprint: str,
        seq: int,
        operation: sql.KeyOperation,
        source: str,
        raw: bytes | None,
        previous: frozenset[pgp.Placement],
        result: frozenset[pgp.Placement],
        actor: str | None = None,
        role: sql.KeyRole | None = None,
        updated: datetime.datetime | None = None,
    ) -> int:
        deletions, additions = pgp.delta_fragments(previous, result)
        if pgp.apply_delta(previous, deletions, additions) != result:
            raise RuntimeError(f"The delta for {fingerprint} does not reproduce its result")
        self.__data.add(
            sql.KeyAttestable(
                fingerprint=fingerprint,
                seq=seq,
                operation=operation,
                source=source,
                input=raw,
                deletions=deletions,
                additions=additions,
                updated=updated or datetime.datetime.now(datetime.UTC),
                actor=actor or self.__asf_uid,
                role=role or self.__role(),
            )
        )
        return seq

    def __block_model(self, key_block: str, ldap_data: cache.EmailUidLookup) -> datatypes.Key:
        # This cache is only held for the session
        if key_block in self.__key_block_models_cache:
            cached_key_models = self.__key_block_models_cache[key_block]
            if len(cached_key_models) == 1:
                return cached_key_models[0]
            else:
                raise ValueError("Expected one key block, got none or multiple")

        key = self.__block_model_create(key_block, ldap_data)
        self.__key_block_models_cache[key_block] = [key]
        return key

    def __block_model_create(self, key_block: str, ldap_data: cache.EmailUidLookup) -> datatypes.Key:
        parts, _ = pgp.certificate_parts(key_block, packet_limit=_MAX_PACKETS_PER_REQUEST)
        public_keys, _ = openpgp.composed.SignedPublicKey.from_armor_many(key_block)
        if len(public_keys) != 1:
            raise ValueError(
                f"This block contains {util.plural(len(public_keys), 'key')};"
                " add one key at a time, or import a KEYS file"
            )
        public_key = public_keys[0]
        key_model = self.public_key_model(public_key, ldap_data, original_key_block=key_block)
        _validate_key_strength(public_key)
        # KEYS file imports skip this, as a weak key there can't sign a release anyway
        _validate_signing_floor(public_key)
        return datatypes.Key(
            status=datatypes.KeyStatus.PARSED,
            key_model=key_model,
            member_ids=sorted(util.openpgp_member_ids(public_key)),
            input=parts[0][1],
        )

    async def __certificate_chain(
        self, fingerprint: str, certificate: sql.SigningCertificate | None
    ) -> tuple[int, frozenset[pgp.Placement]]:
        rows = await self.__data.key_attestable(fingerprint=fingerprint).order_by(sql.KeyAttestable.seq).all()
        if [row.seq for row in rows] != list(range(1, len(rows) + 1)):
            raise RuntimeError(f"The log for {fingerprint} is not contiguous")
        state = pgp.fold_deltas((row.deletions, row.additions) for row in rows)
        if certificate is None:
            return len(rows), state
        if not rows:
            raise RuntimeError(f"The cached head for {fingerprint} has no log")
        if state != pgp.certificate_placements(certificate.ascii_armored_key):
            raise RuntimeError(f"The cached head for {fingerprint} does not match its log")
        return len(rows), state

    async def __database_add_model(
        self, key: datatypes.Key, source: str
    ) -> tuple[outcome.Outcome[datatypes.Key], dict[str, outcome.Outcome[datatypes.KeysPublish]]]:
        await self.__data.begin_immediate()
        status = await self._revise_certificate(key, source)
        if (key.key_model.apache_uid is None) and (status != datatypes.KeyStatus.PARSED):
            await self.__data.rollback()
            raise datatypes.UnknownApacheUidError(
                "OpenPGP key could not be associated with an ASF UID. Import it through a KEYS file instead."
            )
        if status == datatypes.KeyStatus.INSERTED:
            await self.__signature_hints_consume([key])
        await self.__data.commit()
        fingerprint = key.key_model.fingerprint
        if status == datatypes.KeyStatus.PARSED:
            log.info(f"Key {fingerprint} already exists in database")
            return outcome.Result(datatypes.Key(status=status, key_model=key.key_model)), {}
        action = next(action for flag, action in _KEY_AUDIT_ACTIONS if status & flag)
        self.__write_as.append_to_audit_log(
            action=action,
            asf_uid=self.__asf_uid,
            fingerprint=fingerprint,
            key_apache_uid=key.key_model.apache_uid,
        )
        # A changed block can flip an existing signature check, so let its committees catch up
        publications = await self.__sync_committees_for_keys([fingerprint])
        log.info(f"Stored key {fingerprint}")
        return outcome.Result(datatypes.Key(status=status, key_model=key.key_model)), publications

    def __email_lookup(self) -> cache.EmailUidLookup:
        if self.__email_lookup_cache is None:
            self.__email_lookup_cache = cache.email_uid_view()
        return self.__email_lookup_cache

    async def __ensure_one(
        self, key_file_text: str, source: str, associate: bool = True
    ) -> tuple[outcome.Outcome[datatypes.Key], dict[str, outcome.Outcome[datatypes.KeysPublish]]]:
        try:
            key_blocks = util.parse_key_blocks(key_file_text)
        except Exception as e:
            return outcome.Error(e), {}
        if len(key_blocks) != 1:
            return outcome.Error(ValueError("Expected one key block, got none or multiple")), {}
        key_block = key_blocks[0]
        try:
            key = await asyncio.to_thread(self.__block_model_create, key_block, cache.EmailUidLookup({}))
            if key.key_model.apache_uid is None:
                ldap_data = await cache.email_uid_view_or_live()
                key = await asyncio.to_thread(self.__block_model, key_block, ldap_data)
            else:
                self.__key_block_models_cache[key_block] = [key]
        except Exception as e:
            return outcome.Error(e), {}
        if key.key_model.apache_uid is None:
            return outcome.Error(
                datatypes.UnknownApacheUidError(
                    "OpenPGP key could not be associated with an ASF UID. Import it through a KEYS file instead."
                )
            ), {}
        try:
            return await self.__database_add_model(key, source)
        except ValueError as e:
            return outcome.Error(e), {}

    def __head_model(self, fingerprint: str, block: str, apache_uid: str | None) -> sql.SigningCertificate:
        key, _ = openpgp.composed.SignedPublicKey.from_armor(block)
        uids = pgp.user_id_texts(block)
        return sql.SigningCertificate(
            fingerprint=fingerprint,
            latest_self_signature=pgp.latest_self_signature_created_at(key),
            primary_declared_uid=uids[0] if uids else None,
            secondary_declared_uids=uids[1:],
            apache_uid=apache_uid,
            ascii_armored_key=block,
        )

    async def __keys_file_format(
        self,
        committee_key: str,
        key_count_for_header: int,
        key_blocks_str: str,
    ) -> str:
        timestamp_str = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M:%S")
        purpose_text = f"""\
This file contains the {key_count_for_header} OpenPGP public keys used by \
committers of the Apache {committee_key} projects to sign official \
release artifacts. Verifying the signature on a downloaded artifact using one \
of the keys in this file provides confidence that the artifact is authentic \
and was published by the committee.\
"""
        wrapped_purpose = "\n".join(
            textwrap.wrap(
                purpose_text,
                width=62,
                initial_indent="# ",
                subsequent_indent="# ",
                break_long_words=False,
                replace_whitespace=False,
            )
        )

        header_content = f"""\
# Apache Software Foundation (ASF)
# Signing keys for the {committee_key} committee
# Generated at {timestamp_str} UTC
#
{wrapped_purpose}
#
# 1. Import these keys into your GPG keyring:
#    gpg --import KEYS
#
# 2. Verify the signature file against the release artifact:
#    gpg --verify "${{ARTIFACT}}.asc" "${{ARTIFACT}}"
#
# For details on Apache release signing and verification, see:
# https://infra.apache.org/release-signing.html


"""

        full_keys_file_content = header_content + key_blocks_str
        return full_keys_file_content

    def __role(self) -> sql.KeyRole:
        if self.__asf_uid == constants.SYSTEM_SERVICE_UID:
            return sql.KeyRole.SERVICE
        if isinstance(self.__write_as, storage.WriteAsFoundationAdmin | storage.WriteAsCommitteeAdmin):
            return sql.KeyRole.ADMIN
        return sql.KeyRole.USER

    async def __signature_hints_consume(self, keys: list[datatypes.Key]) -> list[str]:
        via = sql.validate_instrumented_attribute
        member_map = {key.key_model.fingerprint: set(key.member_ids) for key in keys}
        all_ids = sorted({member_id for member_ids in member_map.values() for member_id in member_ids})
        if not all_ids:
            return []
        hint_rows = await self.__data.execute(
            sqlmodel.select(via(sql.SignatureHint.hint)).where(via(sql.SignatureHint.hint).in_(all_ids))
        )
        matched = set(hint_rows.scalars().all())
        if not matched:
            return []
        flagged = sorted(fingerprint for fingerprint, member_ids in member_map.items() if member_ids & matched)
        await self.__data.execute(
            sqlmodel.update(sql.SigningCertificate)
            .where(via(sql.SigningCertificate.fingerprint).in_(flagged))
            .values(historic_use=True)
        )
        await self.__data.execute(
            sqlmodel.delete(sql.SignatureHint).where(via(sql.SignatureHint.hint).in_(sorted(matched)))
        )
        return flagged

    async def __sync_committees_for_keys(
        self, fingerprints: list[str]
    ) -> dict[str, outcome.Outcome[datatypes.KeysPublish]]:
        if not fingerprints:
            return {}
        via = sql.validate_instrumented_attribute
        link_rows = await self.__data.execute(
            sqlmodel.select(via(sql.KeyLink.committee_key))
            .where(via(sql.KeyLink.key_fingerprint).in_(fingerprints))
            .distinct()
        )
        committee_keys = sorted(set(link_rows.scalars().all()))
        publications: dict[str, outcome.Outcome[datatypes.KeysPublish]] = {}
        for committee_key in committee_keys:
            _, publication = await self._sync_committee_keys_file(committee_key)
            publications[committee_key] = publication
        await self._recheck_committee_drafts(*committee_keys)
        return publications

    def __uids_asf_uid(self, uids: list[str], ldap_data: cache.EmailUidLookup) -> str | None:
        # Test data
        test_key_uids = [
            "Apache Tooling (For test use only) <apache-tooling@example.invalid>",
        ]

        if uids == test_key_uids:
            # Allow the test key
            if config.is_test_mode() and (self.__asf_uid == "test"):
                # TODO: "test" is already an admin user
                # But we want to narrow that down to only actions like this
                # TODO: Add include_test: bool to user.is_admin?
                return "test"
            if user.is_admin(self.__asf_uid):
                return self.__asf_uid

        # Regular data
        emails = []
        for uid in uids:
            # This returns a lower case email address, whatever the case of the input
            if email := util.email_from_uid(uid):
                if email.endswith("@apache.org"):
                    return email.removesuffix("@apache.org")
                emails.append(email)
        # We did not find a direct @apache.org email address
        # Therefore, search cached LDAP data
        for email in emails:
            if email in ldap_data:
                return ldap_data[email]
        return None

    async def __user_uids(self) -> frozenset[str]:
        if self.__users_cache is None:
            rows = await self.__data.execute(sqlmodel.select(sql.validate_instrumented_attribute(sql.User.asfuid)))
            self.__users_cache = frozenset(rows.scalars().all())
        return self.__users_cache


class CommitteeParticipant(FoundationCommitter):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsCommitteeParticipant,
        data: db.Session,
        committee_key: str,
    ):
        super().__init__(write, write_as, data)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key

    async def _reject_when_reflect_locked(self) -> None:
        # Reflect mode is read-only in ATR, SVN owns the keys.
        if self.__asf_uid == constants.SYSTEM_SERVICE_UID:
            return
        committee = await self.__data.committee(key=self.__committee_key).get()
        if (committee is not None) and (committee.keys_mode is sql.KeysMode.REFLECT):
            raise storage.AccessError(
                f"KEYS for {self.__committee_key} are managed in SVN (reflect mode); ATR is read-only",
                status=409,
            )

    async def associate_fingerprint(self, fingerprint: str) -> outcome.Outcome[datatypes.LinkedCommittee]:
        await self._reject_when_reflect_locked()
        via = sql.validate_instrumented_attribute
        link_values = [{"committee_key": self.__committee_key, "key_fingerprint": fingerprint}]
        try:
            key = await self.__data.signing_certificate(fingerprint=fingerprint).demand(
                storage.AccessError(f"Key not found: {fingerprint}", status=404)
            )
            if (key.apache_uid != self.__asf_uid) and (
                not (await principal.Authorisation(key.apache_uid)).is_participant_of(self.__committee_key)
            ):
                raise storage.AccessError(f"Key owner is not a participant of {self.__committee_key}", status=403)
            link_insert_result = await self.__data.execute(
                sqlite.insert(sql.KeyLink)
                .values(link_values)
                .on_conflict_do_nothing(index_elements=["committee_key", "key_fingerprint"])
                .returning(via(sql.KeyLink.key_fingerprint))
            )
            link_inserted = link_insert_result.one_or_none() is not None
            if not link_inserted:
                # e = storage.AccessError(f"Key not found: {fingerprint}")
                # return storage.OutcomeException(e)
                pass
            await self.__data.commit()
        except Exception as e:
            return outcome.Error(e)
        if link_inserted:
            self.__write_as.append_to_audit_log(
                action="key_associate_committee",
                asf_uid=self.__asf_uid,
                fingerprint=fingerprint,
                committee_key=self.__committee_key,
            )
            await self._recheck_committee_drafts(self.__committee_key)
        try:
            autogenerated_outcome, publication = await self.autogenerate_keys_file()
        except Exception as e:
            return outcome.Error(e)
        return outcome.Result(
            datatypes.LinkedCommittee(
                name=self.__committee_key,
                autogenerated_keys_file=autogenerated_outcome,
                publication=publication,
            )
        )

    async def autogenerate_keys_file(
        self, on_demand: bool = False
    ) -> tuple[outcome.Outcome[int], outcome.Outcome[datatypes.KeysPublish]]:
        await self._reject_when_reflect_locked()
        no_keys = storage.AccessError(
            f"No keys found for committee {self.__committee_key} to generate KEYS file.", status=404
        )
        try:
            committee = await self.committee()
            if not committee.signing_certificates:
                return outcome.Error(no_keys), outcome.Error(no_keys)
            key_count, svn_outcome = await self._sync_committee_keys_file(self.__committee_key, on_demand=on_demand)
        except Exception as e:
            return outcome.Error(e), outcome.Error(e)
        if key_count == 0:
            return outcome.Error(no_keys), svn_outcome
        return outcome.Result(key_count), svn_outcome

    async def committee(self) -> sql.Committee:
        return await self.__data.committee(key=self.__committee_key, _signing_certificates=True).demand(
            storage.AccessError(f"Committee not found: {self.__committee_key}", status=404)
        )

    @property
    def committee_key(self) -> str:
        return self.__committee_key

    async def ensure_associated(
        self,
        keys_file_text: str,
        source: datatypes.KeySource,
        committee_key: str | None = None,
        *,
        svn_path: str = "KEYS",
    ) -> tuple[outcome.List[datatypes.Key], dict[str, outcome.Outcome[datatypes.KeysPublish]]]:
        await self._reject_when_reflect_locked()
        source_string = _source_string(source, committee_key, svn_path=svn_path)
        outcomes, publications = await self.__ensure(keys_file_text, source_string, associate=True)
        if (source is datatypes.KeySource.SVN) or (not outcomes.any_result):
            return outcomes, publications
        # Uploading a KEYS file is an explicit request, so it publishes even in manual mode
        _, publication = await self.autogenerate_keys_file(on_demand=True)
        publications[self.__committee_key] = publication
        return outcomes, publications

    async def ensure_stored(
        self, keys_file_text: str, source: datatypes.KeySource, committee_key: str | None = None
    ) -> tuple[outcome.List[datatypes.Key], dict[str, outcome.Outcome[datatypes.KeysPublish]]]:
        await self._reject_when_reflect_locked()
        source_string = _source_string(source, committee_key)
        outcomes, publications = await self.__ensure(keys_file_text, source_string, associate=False)
        if not outcomes.any_result:
            return outcomes, publications
        # Uploading a KEYS file is an explicit request, so it publishes even in manual mode
        _, publication = await self.autogenerate_keys_file(on_demand=True)
        publications[self.__committee_key] = publication
        return outcomes, publications

    async def import_keys_file(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        source: datatypes.KeySource,
        keys_file_text: str,
        expected_revision: safe.RevisionNumber | None = None,
    ) -> tuple[outcome.List[datatypes.Key], dict[str, outcome.Outcome[datatypes.KeysPublish]]]:
        await self._reject_when_reflect_locked()
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            _committee=True,
        ).demand(storage.AccessError(f"Release not found: {project_key} {version_key}", status=404))
        if release.committee is None:
            raise storage.AccessError("No committee found for release - Invalid state", status=500)
        if release.committee.key != self.__committee_key:
            raise storage.AccessError(
                f"Release {project_key!s} {version_key!s} is not associated with committee {self.__committee_key}",
                status=403,
            )

        outcomes, publications = await self.ensure_associated(keys_file_text, source)
        release_keys_removed = False
        # Remove the KEYS file if 100% imported
        if (outcomes.result_count > 0) and (outcomes.error_count == 0):
            description = "Removed KEYS file after successful import through web interface"

            async def modify(path: safe.StatePath, _old_rev: sql.Revision | None) -> None:
                path_in_new_revision = path / "KEYS"
                await aiofiles.os.remove(path_in_new_revision)

            await self.__write_as.revision.create_revision_with_quarantine(
                project_key,
                version_key,
                self.__asf_uid,
                allowed_phases=frozenset({sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT}),
                description=description,
                modify=modify,
                expected_revision=expected_revision,
            )
            release_keys_removed = True
        self.__write_as.append_to_audit_log(
            action="key_import",
            asf_uid=self.__asf_uid,
            committee_key=self.__committee_key,
            project_key=str(project_key),
            version_key=str(version_key),
            imported_keys=outcomes.result_count,
            failed_keys=outcomes.error_count,
            release_keys_removed=release_keys_removed,
        )
        return outcomes, publications

    def __audit_certificate(self, key: datatypes.Key, status: datatypes.KeyStatus) -> None:
        action = next((action for flag, action in _KEY_AUDIT_ACTIONS if status & flag), None)
        if action is None:
            return
        self.__write_as.append_to_audit_log(
            action=action,
            asf_uid=self.__asf_uid,
            committee_key=self.__committee_key,
            fingerprint=key.key_model.fingerprint,
            key_apache_uid=key.key_model.apache_uid,
            linked=bool(status & datatypes.KeyStatus.LINKED),
        )

    def __block_models(self, keys_file_text: str, ldap_data: cache.EmailUidLookup) -> list[datatypes.Key | Exception]:
        if len(keys_file_text.encode()) > constants.KEYS_FILE_LIMIT_BYTES:
            raise pgp.LimitError(f"The KEYS file is larger than {constants.KEYS_FILE_LIMIT_BYTES} bytes")
        if keys_file_text.count("-----BEGIN PGP PUBLIC KEY BLOCK-----") > _MAX_ARMOR_BLOCKS_PER_REQUEST:
            raise pgp.LimitError(f"The KEYS file has more than {_MAX_ARMOR_BLOCKS_PER_REQUEST} key blocks")
        key_blocks = util.parse_key_blocks(keys_file_text)
        key_list: list[datatypes.Key | Exception] = []
        packets = 0
        certificates = 0
        for key_block in key_blocks:
            try:
                parts, used = pgp.certificate_parts(
                    key_block, packet_limit=_MAX_PACKETS_PER_REQUEST, certificate_limit=_MAX_CERTIFICATES_PER_REQUEST
                )
                if not parts:
                    raise ValueError("no keys found")
            except pgp.LimitError:
                raise
            except Exception as e:
                parts, used = [], len(key_block) * 3 // 8
                key_list.append(ValueError(f"Error loading OpenPGP key block: {e}"))
            packets += used
            certificates += len(parts)
            self.__check_budget(packets, certificates)
            key_list.extend(self.__part_models(parts, ldap_data))
        return _deduplicate_keys(key_list)

    def __check_budget(self, packets: int, certificates: int) -> None:
        if packets > _MAX_PACKETS_PER_REQUEST:
            raise pgp.LimitError(f"The KEYS file has more than {_MAX_PACKETS_PER_REQUEST} packets")
        if certificates > _MAX_CERTIFICATES_PER_REQUEST:
            raise pgp.LimitError(f"The KEYS file has more than {_MAX_CERTIFICATES_PER_REQUEST} certificates")

    async def __database_add_models(
        self, outcomes: outcome.List[datatypes.Key], source: str, associate: bool = True
    ) -> tuple[outcome.List[datatypes.Key], dict[str, outcome.Outcome[datatypes.KeysPublish]]]:
        # Try to upsert all models and link to the committee in one transaction
        publications: dict[str, outcome.Outcome[datatypes.KeysPublish]] = {}
        try:
            outcomes, publications = await self.__database_add_models_core(outcomes, source, associate=associate)
        except Exception as e:
            # This logging is just so that ruff does not erase e
            log.info(f"Post-parse error: {e}")

            def raise_post_parse_error(key: datatypes.Key) -> NoReturn:
                nonlocal e
                # We assume here that the transaction was rolled back correctly
                key = datatypes.Key(status=datatypes.KeyStatus.PARSED, key_model=key.key_model)
                raise datatypes.PublicKeyError(key, e)

            outcomes.update_roes(Exception, raise_post_parse_error)
        return outcomes, publications

    async def __database_add_models_core(
        self,
        outcomes: outcome.List[datatypes.Key],
        source: str,
        associate: bool = True,
    ) -> tuple[outcome.List[datatypes.Key], dict[str, outcome.Outcome[datatypes.KeysPublish]]]:
        key_list = outcomes.results()

        await self.__data.committee(key=self.__committee_key).demand(
            storage.AccessError(f"Committee not found: {self.__committee_key}", status=404)
        )

        statuses: dict[str, datatypes.KeyStatus] = {}
        failures: dict[str, Exception] = {}
        for key in key_list:
            fingerprint = key.key_model.fingerprint
            try:
                await self.__data.begin_immediate()
                status = await self._revise_certificate(key, source)
                await self.__signature_hints_consume([key])
                linked = associate and (await self.__link_certificate(fingerprint))
                await self.__data.commit()
            except Exception as e:
                await self.__data.rollback()
                failures[fingerprint] = e
                continue
            if linked:
                status |= datatypes.KeyStatus.LINKED
            statuses[fingerprint] = status
            self.__audit_certificate(key, status)
        log.info(f"Stored {util.plural(len(statuses), 'key')}")

        def replace_with_status(key: datatypes.Key) -> datatypes.Key:
            fingerprint = key.key_model.fingerprint
            if fingerprint in failures:
                raise datatypes.PublicKeyError(key, failures[fingerprint])
            key.status = statuses[fingerprint]
            return key

        outcomes.update_roes(Exception, replace_with_status)

        changed = sorted(
            fingerprint for fingerprint, status in statuses.items() if status != datatypes.KeyStatus.PARSED
        )
        restored = sorted(
            fingerprint for fingerprint, status in statuses.items() if status & datatypes.KeyStatus.RESTORED
        )
        publications: dict[str, outcome.Outcome[datatypes.KeysPublish]] = {}
        if restored:
            publications = await self.__sync_committees_for_keys(restored)
        if changed:
            await self._recheck_committee_drafts(self.__committee_key)
        return outcomes, publications

    async def __ensure(
        self,
        keys_file_text: str,
        source: str,
        associate: bool = True,
    ) -> tuple[outcome.List[datatypes.Key], dict[str, outcome.Outcome[datatypes.KeysPublish]]]:
        outcomes = outcome.List[datatypes.Key]()
        try:
            ldap_data = await cache.email_uid_view_or_live()
            # TODO: Change self.__block_models to return outcomes
            roes = await asyncio.to_thread(self.__block_models, keys_file_text, ldap_data)
        except Exception as e:
            outcomes.append_error(e)
            return outcomes, {}
        outcomes.extend_roes(Exception, roes)
        # Try adding the keys to the database
        # If not, all keys will be replaced with a PostParseError
        return await self.__database_add_models(outcomes, source, associate=associate)

    async def __link_certificate(self, fingerprint: str) -> bool:
        via = sql.validate_instrumented_attribute
        link_insert_result = await self.__data.execute(
            sqlite.insert(sql.KeyLink)
            .values([{"committee_key": self.__committee_key, "key_fingerprint": fingerprint}])
            .on_conflict_do_nothing(index_elements=["committee_key", "key_fingerprint"])
            .returning(via(sql.KeyLink.key_fingerprint))
        )
        return link_insert_result.one_or_none() is not None

    def __part_models(
        self, parts: list[tuple[str, bytes]], ldap_data: cache.EmailUidLookup
    ) -> list[datatypes.Key | Exception]:
        key_list: list[datatypes.Key | Exception] = []
        for block, span in parts:
            try:
                public_keys, _ = openpgp.composed.SignedPublicKey.from_armor_many(block)
                if len(public_keys) != 1:
                    raise ValueError(f"Expected one certificate in the block, got {len(public_keys)}")
                key_model = self.public_key_model(public_keys[0], ldap_data, original_key_block=block)
                _validate_key_strength(public_keys[0])
                key = datatypes.Key(
                    status=datatypes.KeyStatus.PARSED,
                    key_model=key_model,
                    member_ids=sorted(util.openpgp_member_ids(public_keys[0])),
                    input=span,
                )
                key_list.append(key)
            except Exception as e:
                key_list.append(e)
        return key_list

    async def __signature_hints_consume(self, keys: list[datatypes.Key]) -> list[str]:
        via = sql.validate_instrumented_attribute
        member_map = {key.key_model.fingerprint: set(key.member_ids) for key in keys}
        all_ids = sorted({member_id for member_ids in member_map.values() for member_id in member_ids})
        if not all_ids:
            return []
        hint_rows = await self.__data.execute(
            sqlmodel.select(via(sql.SignatureHint.hint)).where(via(sql.SignatureHint.hint).in_(all_ids))
        )
        matched = set(hint_rows.scalars().all())
        if not matched:
            return []
        flagged = sorted(fingerprint for fingerprint, member_ids in member_map.items() if member_ids & matched)
        await self.__data.execute(
            sqlmodel.update(sql.SigningCertificate)
            .where(via(sql.SigningCertificate.fingerprint).in_(flagged))
            .values(historic_use=True)
        )
        await self.__data.execute(
            sqlmodel.delete(sql.SignatureHint).where(via(sql.SignatureHint.hint).in_(sorted(matched)))
        )
        return flagged

    async def __sync_committees_for_keys(
        self, fingerprints: list[str]
    ) -> dict[str, outcome.Outcome[datatypes.KeysPublish]]:
        if not fingerprints:
            return {}
        via = sql.validate_instrumented_attribute
        link_rows = await self.__data.execute(
            sqlmodel.select(via(sql.KeyLink.committee_key))
            .where(via(sql.KeyLink.key_fingerprint).in_(fingerprints))
            .distinct()
        )
        committee_keys = sorted(set(link_rows.scalars().all()))
        publications: dict[str, outcome.Outcome[datatypes.KeysPublish]] = {}
        for committee_key in committee_keys:
            _, publication = await self._sync_committee_keys_file(committee_key)
            publications[committee_key] = publication
        await self._recheck_committee_drafts(*committee_keys)
        return publications


class CommitteeMember(CommitteeParticipant):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsCommitteeMember,
        data: db.Session,
        committee_key: str,
    ):
        super().__init__(write, write_as, data, committee_key)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key

    async def set_keys_mode(self, mode: sql.KeysMode) -> bool:
        committee = await self.__data.committee(key=self.__committee_key).demand(
            storage.AccessError(f"Committee not found: {self.__committee_key}", status=404)
        )
        if committee.keys_mode is mode:
            return False
        committee.keys_mode = mode
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            committee_key=self.__committee_key,
            keys_mode=mode.value,
        )
        return True


class FoundationAdmin(CommitteeMember):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsCommitteeAdmin,
        data: db.Session,
        committee_key: str,
    ):
        super().__init__(write, write_as, data, committee_key)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key

    async def check_svn_change(
        self, revision: int, committer: str, before: dict[str, str], after: dict[str, str]
    ) -> None:
        committee = await self.__data.committee(key=self.__committee_key).demand(
            storage.AccessError(f"Committee not found: {self.__committee_key}", status=404)
        )
        roster = frozenset([*committee.committee_members, *committee.committers, *committee.release_managers])
        findings = await asyncio.to_thread(self.__svn_findings, before, after, roster)
        if not findings:
            return
        alert = construct.suspicious_keys_notification(self.__committee_key, revision, committer, findings)
        self.__data.add(
            sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.MESSAGE_SEND,
                task_args=alert.as_task_args(),
                asf_uid=self.__asf_uid,
            )
        )
        await self.__data.commit()
        findings_json: list[basic.JSON] = [finding for finding in findings]
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            committee_key=self.__committee_key,
            revision=revision,
            committer=committer,
            findings=findings_json,
        )

    @property
    def committee_key(self) -> str:
        return self.__committee_key

    async def delete_committee_keys(
        self, source: datatypes.KeySource
    ) -> tuple[int, int, outcome.Outcome[datatypes.KeysPublish] | None]:
        await self._reject_when_reflect_locked()
        source_string = _source_string(source)
        via = sql.validate_instrumented_attribute
        await self.__data.committee(key=self.__committee_key).demand(
            storage.AccessError(f"Committee not found: {self.__committee_key}", status=404)
        )

        await self.__data.begin_immediate()
        link_rows = await self.__data.execute(
            sqlmodel.select(via(sql.KeyLink.key_fingerprint)).where(
                via(sql.KeyLink.committee_key) == self.__committee_key
            )
        )
        unlinked = sorted(set(link_rows.scalars().all()))
        if not unlinked:
            await self.__data.commit()
            return (0, 0, None)

        num_unlinked = len(unlinked)
        fingerprints: list[basic.JSON] = [fingerprint for fingerprint in unlinked]
        await self.__data.execute(
            sqlmodel.delete(sql.KeyLink).where(via(sql.KeyLink.committee_key) == self.__committee_key)
        )
        still_linked_rows = await self.__data.execute(
            sqlmodel.select(via(sql.KeyLink.key_fingerprint)).where(via(sql.KeyLink.key_fingerprint).in_(unlinked))
        )
        still_linked = set(still_linked_rows.scalars().all())
        orphaned = [fingerprint for fingerprint in unlinked if fingerprint not in still_linked]

        orphaned_rows = await self.__data.execute(
            sqlmodel.select(sql.SigningCertificate).where(
                via(sql.SigningCertificate.fingerprint).in_(orphaned),
                via(sql.SigningCertificate.deleted).is_(None),
            )
        )
        num_deleted = 0
        for certificate in orphaned_rows.scalars().all():
            await self._delete_certificate(certificate, source_string)
            num_deleted += 1

        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            committee_key=self.__committee_key,
            keys_unlinked=num_unlinked,
            keys_deleted=num_deleted,
            fingerprints=fingerprints,
        )
        try:
            _, publication = await self._sync_committee_keys_file(self.__committee_key)
        except Exception as e:
            self.__write_as.append_to_audit_log(
                action="delete_committee_keys_sync_failed",
                asf_uid=self.__asf_uid,
                committee_key=self.__committee_key,
                keys_unlinked=num_unlinked,
                keys_deleted=num_deleted,
                fingerprints=fingerprints,
                error=str(e),
            )
            raise

        await self._recheck_committee_drafts(self.__committee_key)
        return (num_unlinked, num_deleted, publication)

    async def dissociate_fingerprints(
        self, fingerprints: list[str]
    ) -> tuple[list[str], outcome.Outcome[datatypes.KeysPublish] | None]:
        await self._reject_when_reflect_locked()
        via = sql.validate_instrumented_attribute
        await self.__data.committee(key=self.__committee_key).demand(
            storage.AccessError(f"Committee not found: {self.__committee_key}", status=404)
        )
        await self.__data.begin_immediate()
        removed_rows = await self.__data.execute(
            sqlmodel.delete(sql.KeyLink)
            .where(
                via(sql.KeyLink.committee_key) == self.__committee_key,
                via(sql.KeyLink.key_fingerprint).in_(fingerprints),
            )
            .returning(via(sql.KeyLink.key_fingerprint))
        )
        removed = sorted(removed_rows.scalars().all())
        await self.__data.commit()
        if not removed:
            return (removed, None)
        self.__write_as.append_to_audit_log(
            action="key_dissociate_committee",
            asf_uid=self.__asf_uid,
            committee_key=self.__committee_key,
            fingerprints=[fingerprint for fingerprint in removed],
        )
        _, publication = await self._sync_committee_keys_file(self.__committee_key)
        await self._recheck_committee_drafts(self.__committee_key)
        return (removed, publication)

    async def reflect_from_svn(self, keys_files: dict[str, str]) -> datatypes.KeysReflection:
        # Bring the committee's keys into line with its SVN KEYS file: add what SVN holds, drop what
        # SVN dropped, but keep and flag any key that's signed artifacts here rather than dropping it.
        committee = await self.__data.committee(key=self.__committee_key).get()
        if (committee is None) or (committee.keys_mode is not sql.KeysMode.REFLECT):
            raise storage.AccessError(f"KEYS for {self.__committee_key} are no longer in reflect mode", status=409)
        via = sql.validate_instrumented_attribute
        linked_rows = await self.__data.execute(
            sqlmodel.select(via(sql.KeyLink.key_fingerprint)).where(
                via(sql.KeyLink.committee_key) == self.__committee_key
            )
        )
        linked = frozenset(linked_rows.scalars().all())
        flagged_rows = await self.__data.execute(
            sqlmodel.select(via(sql.KeyLink.key_fingerprint)).where(
                via(sql.KeyLink.committee_key) == self.__committee_key,
                via(sql.KeyLink.svn_removed_flagged).is_not(None),
            )
        )
        flagged = frozenset(flagged_rows.scalars().all())

        # Store and link every key the file holds
        present_keys: set[str] = set()
        errors = 0
        reliable = True
        for svn_path, keys_file_text in keys_files.items():
            outcomes, _ = await self.ensure_associated(
                keys_file_text, datatypes.KeySource.SVN, self.__committee_key, svn_path=svn_path
            )
            file_keys = outcomes.results()
            present_keys.update(key.key_model.fingerprint for key in file_keys)
            errors += outcomes.error_count

            # A file that parsed into blocks but yielded no keys is a bad read, not an empty KEYS file.
            # Skip removals then, so a transient parse error can't strip a committee's keys.
            if (not file_keys) and util.parse_key_blocks(keys_file_text):
                reliable = False
        present = frozenset(present_keys)

        import atr.db.interaction as interaction

        counts = await interaction.certificate_artifact_counts(self.__data, sorted(linked))
        in_use = frozenset(fingerprint for fingerprint, count in counts.items() if count > 0)
        plan = _reflection_plan(present, linked, in_use, flagged)
        to_remove = plan.to_remove if reliable else frozenset()
        to_flag = plan.to_flag if reliable else frozenset()

        if to_remove:
            await self.dissociate_fingerprints(sorted(to_remove))
        if to_flag or plan.to_clear:
            now = datetime.datetime.now(datetime.UTC)
            if to_flag:
                await self.__data.execute(
                    sqlmodel.update(sql.KeyLink)
                    .where(
                        via(sql.KeyLink.committee_key) == self.__committee_key,
                        via(sql.KeyLink.key_fingerprint).in_(sorted(to_flag)),
                    )
                    .values(svn_removed_flagged=now)
                )
            if plan.to_clear:
                await self.__data.execute(
                    sqlmodel.update(sql.KeyLink)
                    .where(
                        via(sql.KeyLink.committee_key) == self.__committee_key,
                        via(sql.KeyLink.key_fingerprint).in_(sorted(plan.to_clear)),
                    )
                    .values(svn_removed_flagged=None)
                )
            await self.__data.commit()
        if plan.to_clear:
            await self._recheck_committee_drafts(self.__committee_key)

        if to_flag:
            flagged_json: list[basic.JSON] = [fingerprint for fingerprint in sorted(to_flag)]
            self.__write_as.append_to_audit_log(
                action="keys_reflect_flagged",
                asf_uid=self.__asf_uid,
                committee_key=self.__committee_key,
                fingerprints=flagged_json,
            )
            log.warning(
                f"Reflect: {self.__committee_key} lost {util.plural(len(to_flag), 'key')} from its SVN "
                "KEYS file that are still in use in ATR; kept and flagged for the PMC"
            )
        return datatypes.KeysReflection(
            added=len(present - linked),
            removed=len(to_remove),
            flagged=len(to_flag),
            cleared=len(plan.to_clear),
            reliable=reliable,
            errors=errors,
        )

    def __svn_certificate_blocks(self, armored: str) -> list[str]:
        try:
            parts, _ = pgp.certificate_parts(armored, packet_limit=_MAX_PACKETS_PER_REQUEST)
        except pgp.LimitError:
            raise
        except Exception:
            return []
        return [block for block, _ in parts]

    def __svn_certificates(self, keys_files: dict[str, str]) -> dict[str, list[str]]:
        blocks = [
            block
            for keys_file_text in keys_files.values()
            for armored in util.parse_key_blocks(keys_file_text)
            for block in self.__svn_certificate_blocks(armored)
        ]
        certificates: dict[str, list[str]] = {}
        for block in blocks:
            if fingerprint := self.__svn_fingerprint(block):
                certificates.setdefault(fingerprint, []).append(block)
        return certificates

    def __svn_findings(self, before: dict[str, str], after: dict[str, str], roster: frozenset[str]) -> list[str]:
        known = self.__svn_certificates(before)
        return [
            f"{fingerprint.upper()} {problem}"
            for fingerprint, blocks in sorted(self.__svn_certificates(after).items())
            if (fingerprint not in known) and (problem := self.__svn_key_problem(fingerprint, blocks, roster))
        ]

    def __svn_fingerprint(self, block: str) -> str | None:
        try:
            return pgp.certificate_block_fingerprint(block)
        except Exception:
            return None

    def __svn_key_problem(self, fingerprint: str, blocks: list[str], roster: frozenset[str]) -> str | None:
        user_ids = [uid.lower() for block in blocks for uid in pgp.user_id_texts(block)]
        if not user_ids:
            return "would be refused by ATR: it has no user ID"
        addresses = sorted(
            {email for uid in user_ids if (email := util.email_from_uid(uid)) and email.endswith("@apache.org")}
        )
        holders = {address.removesuffix("@apache.org") for address in addresses}
        if holders and roster and holders.isdisjoint(roster):
            return f"claims {', '.join(addresses)}, not on the {self.__committee_key} roster"
        try:
            key = pgp.certificate_for_fingerprint(blocks[0], fingerprint)
            if key is None:
                return "could not be read by ATR"
            _validate_key_strength(key)
        except Exception as e:
            return f"would be refused by ATR: {e}"
        return None


def _validate_key_strength(key: openpgp.composed.SignedPublicKey) -> None:
    """Raise ValueError if the key is recently-generated and does not meet the minimum cryptographic strength."""
    if pgp.slh_dsa_key(key.primary_key):
        return
    algorithm = _algorithm_id(key.public_key_algorithm)
    length = _key_length(key)
    created = datetime.datetime.fromtimestamp(key.created_at, tz=datetime.UTC)
    if created > datetime.datetime(2026, 4, 1, 0, 0, 0, tzinfo=datetime.UTC):
        if algorithm not in _APPROVED_KEY_ALGORITHMS:
            raise ValueError(
                f"Key algorithm {_algorithm_name(algorithm)} is not accepted for upload; use RSA, ECDSA, or EdDSA"
            )
        if (algorithm in _RSA_ALGORITHMS) and (length < _RSA_MINIMUM_BITS):
            raise ValueError(
                f"RSA key size {length} bits is below the minimum of {_RSA_MINIMUM_BITS} bits required by Apache policy"
            )
        if (algorithm not in _RSA_ALGORITHMS) and (length < _EC_MINIMUM_BITS):
            raise ValueError(f"Elliptic curve key size {length} bits is below the minimum of {_EC_MINIMUM_BITS} bits")


def _validate_signing_floor(key: openpgp.composed.SignedPublicKey) -> None:
    for facts in pgp.signing_key_facts(key):
        if (not facts.can_sign) or facts.revoked:
            continue
        if shortfall := pgp.signing_strength_shortfall(facts.algorithm, facts.length_bits):
            raise ValueError(
                f"Signing key {facts.fingerprint.upper()}: {shortfall}; 4096 bit RSA is recommended for new keys"
            )
