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
import dataclasses
import datetime
import hashlib
import io
import itertools
from collections.abc import Iterable
from typing import Final, Literal

import openpgp

import atr.sealing as sealing

# https://www.iana.org/assignments/openpgp#openpgp-public-key-algorithms
ALGORITHM_IDS: Final[dict[str, int]] = {
    "rsa": 1,
    "rsa-encrypt": 2,
    "rsa-sign": 3,
    "elgamal-encrypt": 16,
    "dsa": 17,
    "ecdh": 18,
    "ecdsa": 19,
    "elgamal": 20,
    "diffie-hellman": 21,
    "eddsa-legacy": 22,
    "x25519": 25,
    "x448": 26,
    "ed25519": 27,
    "ed448": 28,
    "ml-dsa-65-ed25519": 30,
    "ml-dsa-87-ed448": 31,
    "slh-dsa-shake-128s": 32,
    "slh-dsa-shake-128f": 33,
    "slh-dsa-shake-256s": 34,
    "ml-kem-768-x25519": 35,
    "ml-kem-1024-x448": 36,
}
ALGORITHMS_BY_ID: Final[dict[int, str]] = {algorithm_id: name for name, algorithm_id in ALGORITHM_IDS.items()}
# The floor below which no key may sign a release, however old it is
MINIMUM_SIGNING_BITS: Final[int] = 2048
SLH_DSA_SHAKE_256S: Final[str] = "slh-dsa-shake-256s"

_CERTIFICATION_REVOCATION_SIGNATURE_TYPE: Final[str] = "cert-revocation"
# The self-certifications which carry key expiry and capabilities. A revocation sits alongside these
# on a user binding, but declares neither, so it can't stand in for one
_CERTIFICATION_SIGNATURE_TYPES: Final[frozenset[str]] = frozenset(
    {"cert-generic", "cert-persona", "cert-casual", "cert-positive"}
)
_KEY_REVOCATION_SIGNATURE_TYPE: Final[str] = "key-revocation"
_SUBKEY_BINDING_SIGNATURE_TYPE: Final[str] = "subkey-binding"
_SUBKEY_REVOCATION_SIGNATURE_TYPE: Final[str] = "subkey-revocation"

_ARMOR_BEGIN: Final[str] = "-----BEGIN PGP PUBLIC KEY BLOCK-----"
_ARMOR_END: Final[str] = "-----END PGP PUBLIC KEY BLOCK-----"
_EC_SIGNING_ALGORITHMS: Final[frozenset[str]] = frozenset({"ecdsa", "ed25519", "ed448", "eddsa-legacy"})
_RECOMMENDED_CURVE_BITS: Final[int] = 384
_RECOMMENDED_RSA_BITS: Final[int] = 3072
# Elliptic curve sizes aren't comparable to RSA ones, so the signing floor only applies here
_RSA_SIGNING_ALGORITHMS: Final[frozenset[str]] = frozenset({"rsa", "rsa-sign"})
_PRIMARY_KEY_TAG: Final[int] = 6
_PUBLIC_SUBKEY_TAG: Final[int] = 14
_SIGNATURE_TAG: Final[int] = 2
_SKIPPABLE_PACKET_TAGS: Final[frozenset[int]] = frozenset({10, 12, 21})
_SLH_DSA_CHUNK_SIZE: Final[int] = 1024 * 1024
_SLH_DSA_MINIMUM_DIGEST_SIZE: Final[int] = 32
_USER_ATTRIBUTE_TAG: Final[int] = 17
_USER_ID_TAG: Final[int] = 13

ComponentKind = Literal["primary", "user-id", "user-attribute", "subkey"]
Placement = tuple[tuple[int, bytes], tuple[int, bytes] | None]


@dataclasses.dataclass(frozen=True)
class Component:
    kind: ComponentKind
    label: str
    flags: str | None
    revoked: bool
    self_signatures: int
    other_signatures: int
    facts: SigningKeyFacts | None


class LimitError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class SigningKeyFacts:
    """The stored form of one key which can carry a signature, the primary or one of its subkeys."""

    fingerprint: str
    key_id: str
    is_primary: bool
    algorithm: str
    length_bits: int | None
    created: datetime.datetime
    expires: datetime.datetime | None
    revoked: bool
    can_sign: bool


@dataclasses.dataclass(frozen=True)
class SigningKeyStatus:
    # False when the signature names no key we hold, in which case nothing below has been evaluated
    identified: bool
    # The key which issued the signature, being a subkey wherever one was used, else the primary
    fingerprint: str | None
    # The earliest expiration across the primary key and the issuing subkey, whichever binds first
    expires: datetime.datetime | None
    # False only when the issuing key declares capabilities which exclude signing
    can_sign: bool
    # True where the issuing key carries a revocation, or hangs beneath a primary which does
    revoked: bool
    # The algorithm and size of the issuing key, not the primary above it
    algorithm: str | None
    length_bits: int | None


def algorithm_name(key: openpgp.packet.PublicKey | openpgp.packet.PublicSubkey) -> str:
    return ALGORITHMS_BY_ID.get(key.algorithm.id, key.public_key_algorithm)


def apply_delta(state: frozenset[Placement], deletions: bytes | None, additions: bytes | None) -> frozenset[Placement]:
    primary = next((head for head, frame in state if (frame is None) and (head[0] == _PRIMARY_KEY_TAG)), None)
    removed = fragment_placements(deletions, primary) if (deletions is not None) else frozenset()
    added = fragment_placements(additions, primary) if (additions is not None) else frozenset()
    attached = {head for head, frame in removed if frame is not None}
    bare = {
        head for head, frame in removed if (frame is None) and (head not in attached) and (head[0] != _PRIMARY_KEY_TAG)
    }
    kept = {
        (head, frame)
        for head, frame in state
        if (head not in bare) and ((frame is None) or ((head, frame) not in removed))
    }
    return frozenset(kept | added)


def certificate_block(placements: frozenset[Placement]) -> str:
    return _armored(fragment_bytes(placements))


def certificate_block_fingerprint(block: str) -> str:
    frames = _frames(_dearmored(block))
    if (not frames) or (frames[0][0] != _PRIMARY_KEY_TAG):
        raise ValueError("The block does not begin with a primary key packet")
    value = openpgp.packet.Packet.from_bytes(_framed(*frames[0])).value
    if not isinstance(value, openpgp.packet.PublicKey):
        raise ValueError("The primary packet is not a public key")
    return value.fingerprint.lower()


def certificate_block_shape(keys: list[openpgp.composed.SignedPublicKey], fingerprint: str) -> str:
    fingerprints = [key.fingerprint.lower() for key in keys]
    matches = fingerprints.count(fingerprint.lower())
    if not keys:
        return "empty"
    if matches == 0:
        return "wrong-fingerprint" if (len(keys) == 1) else "no-own-certificate"
    if matches > 1:
        return "own-certificate-repeated"
    if len(keys) == 1:
        return "single"
    return "multi-own-first" if (fingerprints[0] == fingerprint.lower()) else "multi-own-not-first"


def certificate_blocks(text: str) -> list[str]:
    return [block for block, _ in certificate_parts(text)[0]]


def certificate_components(
    key: openpgp.composed.SignedPublicKey, *, at: datetime.datetime | None = None
) -> list[Component]:
    at = at or datetime.datetime.now(datetime.UTC)
    timestamp = at.timestamp()
    fingerprint = key.fingerprint.lower()
    key_id = key.key_id.lower()
    facts = signing_key_facts(key, at=at)
    primary_signatures = [*key.details.direct_signatures, *key.details.revocation_signatures]
    components = [
        _key_component(
            "primary", facts[0], _effective_self_signature(key, timestamp), primary_signatures, fingerprint, key_id
        )
    ]
    components.extend(
        _identity_component("user-id", user.id, user.signatures, fingerprint, key_id, timestamp)
        for user in key.details.users
    )
    for attribute in key.details.user_attributes:
        label = _attribute_label(attribute.attr)
        components.append(
            _identity_component("user-attribute", label, attribute.signatures, fingerprint, key_id, timestamp)
        )
    for subkey_facts, subkey in zip(facts[1:], key.public_subkeys, strict=True):
        binding = _latest_binding_signature(subkey, timestamp)
        components.append(_key_component("subkey", subkey_facts, binding, subkey.signatures, fingerprint, key_id))
    return components


def certificate_for_fingerprint(armored: str, fingerprint: str) -> openpgp.composed.SignedPublicKey | None:
    keys, _ = openpgp.composed.SignedPublicKey.from_armor_many(armored)
    matches = [key for key in keys if key.fingerprint.lower() == fingerprint.lower()]
    if len(matches) > 1:
        raise ValueError(f"Certificate {fingerprint} appears {len(matches)} times in the block")
    return matches[0] if matches else None


def certificate_parts(
    text: str, *, packet_limit: int | None = None, certificate_limit: int | None = None
) -> tuple[list[tuple[str, bytes]], int]:
    data = _dearmored(text)
    offsets = _frame_offsets(data, packet_limit)
    starts = [index for index, (tag, _, _, _) in enumerate(offsets) if tag == _PRIMARY_KEY_TAG]
    if (certificate_limit is not None) and (len(starts) > certificate_limit):
        raise LimitError(f"More than {certificate_limit} certificates in one block")
    parts = []
    for begin, end in itertools.pairwise([*starts, len(offsets)]):
        segment = offsets[begin:end]
        block = _armored(b"".join(_framed(tag, data[body:stop]) for tag, _, body, stop in segment))
        parts.append((block, data[segment[0][1] : segment[-1][3]]))
    return parts, len(offsets)


def certificate_placements(block: str) -> frozenset[Placement]:
    return fragment_placements(_dearmored(block))


def certificate_rearmored(block: str) -> str:
    text = block.strip()
    lines = text.splitlines()
    if (
        (not lines)
        or (lines[0].strip() != _ARMOR_BEGIN)
        or (lines[-1].strip() != _ARMOR_END)
        or any(line.strip().startswith(("-----BEGIN", "-----END")) for line in lines[1:-1])
    ):
        raise ValueError("Expected exactly one complete public key armor block")
    return _armored(_dearmored(text))


def certificate_spans(text: str) -> list[bytes]:
    data = _dearmored(text)
    starts = [start for tag, start, _, _ in _frame_offsets(data) if tag == _PRIMARY_KEY_TAG]
    bounds = [*starts, len(data)]
    return [data[begin:end] for begin, end in itertools.pairwise(bounds)]


def delta_fragments(previous: frozenset[Placement], result: frozenset[Placement]) -> tuple[bytes | None, bytes | None]:
    primaries = {head for head, frame in (previous | result) if (frame is None) and (head[0] == _PRIMARY_KEY_TAG)}
    if len(primaries) != 1:
        raise ValueError("The states do not share one primary key")
    primary = next(iter(primaries))
    removed = previous - result
    added = result - previous
    gone = {head for head, frame in removed if frame is None}
    deletions = {(head, frame) for head, frame in removed if head not in gone}
    deletions.update((head, None) for head, _ in removed if head != primary)
    additions = set(added)
    additions.update((head, None) for head, _ in added if head != primary)
    return _fragment_or_none(deletions, primary), _fragment_or_none(additions, primary)


def fold_deltas(deltas: Iterable[tuple[bytes | None, bytes | None]]) -> frozenset[Placement]:
    state: frozenset[Placement] = frozenset()
    for deletions, additions in deltas:
        state = apply_delta(state, deletions, additions)
    return state


def fragment_bytes(placements: frozenset[Placement], primary: tuple[int, bytes] | None = None) -> bytes:
    sections: dict[tuple[int, bytes], list[tuple[int, bytes]]] = {}
    for head, frame in placements:
        attached = sections.setdefault(head, [])
        if frame is not None:
            attached.append(frame)
    primaries = [head for head in sections if head[0] == _PRIMARY_KEY_TAG]
    if primary is None:
        if len(primaries) != 1:
            raise ValueError("A fragment must hold exactly one primary key packet")
        primary = primaries[0]
    if any(head != primary for head in primaries):
        raise ValueError("The fragment holds another primary key")
    value = openpgp.packet.Packet.from_bytes(_framed(*primary)).value
    if not isinstance(value, openpgp.packet.PublicKey):
        raise ValueError("The primary packet is not a public key")
    with_primary = (primary, None) in placements
    return _emitted_sections(sections, primary, value.fingerprint.lower(), value.key_id.lower(), with_primary)


def fragment_placements(data: bytes, primary: tuple[int, bytes] | None = None) -> frozenset[Placement]:
    frames = _frames(data)
    if any(tag in _SKIPPABLE_PACKET_TAGS for tag, _ in frames):
        raise ValueError("The fragment holds a packet which fragments never carry")
    placements: set[Placement] = set()
    if primary is None:
        if (not frames) or (frames[0][0] != _PRIMARY_KEY_TAG):
            raise ValueError("The fragment does not begin with a primary key packet")
        primary, frames = frames[0], frames[1:]
        placements.add((primary, None))
    if any(tag == _PRIMARY_KEY_TAG for tag, _ in frames):
        raise ValueError("The fragment holds a primary key packet it may not carry")
    head = primary
    for tag, body in frames:
        if tag in (_USER_ID_TAG, _USER_ATTRIBUTE_TAG, _PUBLIC_SUBKEY_TAG):
            head = (tag, body)
            placements.add((head, None))
            continue
        placements.add((head, (tag, body)))
    return frozenset(placements)


def key_expires_at(
    key: openpgp.composed.SignedPublicKey, *, at: datetime.datetime | None = None
) -> datetime.datetime | None:
    effective = _effective_self_signature(key, (at or datetime.datetime.now(datetime.UTC)).timestamp())
    if effective is None:
        return None
    key_expiration_seconds = effective.key_expiration_time()
    if not key_expiration_seconds:
        return None
    return datetime.datetime.fromtimestamp(key.created_at + key_expiration_seconds, tz=datetime.UTC)


def latest_self_signature(
    key: openpgp.composed.SignedPublicKey, *, at: datetime.datetime | None = None
) -> openpgp.packet.Signature | None:
    timestamp = (at or datetime.datetime.now(datetime.UTC)).timestamp()
    signatures = _direct_self_signatures(key)
    signatures.extend(_binding_self_signatures(key, timestamp))
    return _latest_signature(signatures, timestamp)


def latest_self_signature_created_at(
    key: openpgp.composed.SignedPublicKey, *, at: datetime.datetime | None = None
) -> datetime.datetime | None:
    signature = latest_self_signature(key, at=at)
    if signature is None:
        return None
    created = signature.created()
    if created is None:
        return None
    return datetime.datetime.fromtimestamp(created, tz=datetime.UTC)


def merge_certificate_blocks(blocks: list[str]) -> str:
    if not blocks:
        raise ValueError("No certificate blocks to merge")
    grouped = [_certificate_groups(_frames(_dearmored(block))) for block in blocks]
    primary_bodies = {groups[0][0][1] for groups in grouped}
    if len(primary_bodies) > 1:
        raise ValueError("The blocks hold different primary keys")
    primary = openpgp.packet.Packet.from_bytes(_framed(*grouped[0][0][0])).value
    if not isinstance(primary, openpgp.packet.PublicKey):
        raise ValueError("The primary packet is not a public key")
    sections: dict[tuple[int, bytes], dict[tuple[int, bytes], None]] = {}
    for groups in grouped:
        for head, attached in groups:
            merged = sections.setdefault(head, {})
            for frame in attached:
                if not _local_certification_frame(frame):
                    merged.setdefault(frame)
    data = _emitted_sections(
        {head: list(frames) for head, frames in sections.items()},
        grouped[0][0][0],
        primary.fingerprint.lower(),
        primary.key_id.lower(),
        True,
    )
    openpgp.composed.SignedPublicKey.from_bytes(data)
    return _armored(data)


def public_params_bits(public_params: openpgp.types.PublicParams) -> int | None:
    for bits in (public_params.rsa_bits, public_params.dsa_bits, public_params.curve_bits):
        if isinstance(bits, int):
            return bits
    return None


def revocations_dropped(
    previous: openpgp.composed.SignedPublicKey,
    incoming: openpgp.composed.SignedPublicKey,
    *,
    at: datetime.datetime | None = None,
) -> set[str]:
    """Signing keys revoked in `previous` but still present and no longer revoked in `incoming`."""
    # A revocation is irreversible and survives a minimised re-export, so a signing key coming back from
    # revoked to live is a stripped block. A key dropped altogether is left to the caller
    at = at or datetime.datetime.now(datetime.UTC)
    incoming_facts = {facts.fingerprint: facts for facts in signing_key_facts(incoming, at=at)}
    dropped = set()
    for facts in signing_key_facts(previous, at=at):
        if not facts.revoked:
            continue
        current = incoming_facts.get(facts.fingerprint)
        if (current is not None) and (not current.revoked):
            dropped.add(facts.fingerprint)
    return dropped


def signing_key_facts(
    key: openpgp.composed.SignedPublicKey, *, at: datetime.datetime | None = None
) -> list[SigningKeyFacts]:
    """Every key in a certificate which can carry a signature, the primary first."""
    at = at or datetime.datetime.now(datetime.UTC)
    timestamp = at.timestamp()
    primary = key.primary_key
    primary_revoked = _primary_is_revoked(key)
    primary_expires = key_expires_at(key, at=at)
    facts = [
        SigningKeyFacts(
            fingerprint=key.fingerprint.lower(),
            key_id=key.key_id.lower(),
            is_primary=True,
            algorithm=algorithm_name(primary),
            length_bits=public_params_bits(key.public_params),
            created=datetime.datetime.fromtimestamp(key.created_at, tz=datetime.UTC),
            expires=primary_expires,
            revoked=primary_revoked,
            can_sign=_can_sign(primary) and _declares_signing(_effective_self_signature(key, timestamp)),
        )
    ]

    for subkey in key.public_subkeys:
        binding_signature = _latest_binding_signature(subkey, timestamp)
        # A subkey is only usable while its own binding and the primary above it both hold
        expirations = [
            expiration
            for expiration in (primary_expires, _subkey_expires_at(subkey, binding_signature))
            if expiration is not None
        ]
        facts.append(
            SigningKeyFacts(
                fingerprint=subkey.key.fingerprint.lower(),
                key_id=subkey.key.key_id.lower(),
                is_primary=False,
                algorithm=algorithm_name(subkey.key),
                length_bits=public_params_bits(subkey.key.public_params),
                created=datetime.datetime.fromtimestamp(subkey.key.created_at, tz=datetime.UTC),
                expires=min(expirations) if expirations else None,
                revoked=primary_revoked or _subkey_is_revoked(primary, subkey),
                can_sign=_can_sign(subkey.key) and _declares_signing(binding_signature),
            )
        )
    return facts


def signing_key_status(
    key: openpgp.composed.SignedPublicKey,
    issuer_fingerprints: set[str],
    issuer_key_ids: set[str],
    *,
    at: datetime.datetime | None = None,
) -> SigningKeyStatus:
    """Validity of the key which issued a signature, be that the primary key or one of its subkeys."""
    at = at or datetime.datetime.now(datetime.UTC)
    timestamp = at.timestamp()
    primary = key.primary_key
    primary_revoked = _primary_is_revoked(key)
    subkey = _issuing_subkey(key, issuer_fingerprints, issuer_key_ids)
    if subkey is not None:
        # A subkey is only usable while its own binding and the primary above it both hold
        binding_signature = _latest_binding_signature(subkey, timestamp)
        expirations = [
            expiration
            for expiration in (key_expires_at(key, at=at), _subkey_expires_at(subkey, binding_signature))
            if expiration is not None
        ]
        return SigningKeyStatus(
            identified=True,
            fingerprint=subkey.key.fingerprint.lower(),
            expires=min(expirations) if expirations else None,
            can_sign=_can_sign(subkey.key) and _declares_signing(binding_signature),
            # Revoking the primary revokes everything beneath it, so a live subkey binding isn't enough
            revoked=primary_revoked or _subkey_is_revoked(primary, subkey),
            algorithm=algorithm_name(subkey.key),
            length_bits=public_params_bits(subkey.key.public_params),
        )

    if _issuer_is_primary(key, issuer_fingerprints, issuer_key_ids):
        return SigningKeyStatus(
            identified=True,
            fingerprint=key.fingerprint.lower(),
            expires=key_expires_at(key, at=at),
            can_sign=_can_sign(primary) and _declares_signing(_effective_self_signature(key, timestamp)),
            revoked=primary_revoked,
            algorithm=algorithm_name(primary),
            length_bits=public_params_bits(key.public_params),
        )

    # Naming no key we hold is not the same as naming the primary, and a signature we can't attribute
    # is one we can't judge, so report it as such rather than borrowing the primary's answer
    return SigningKeyStatus(
        identified=False,
        fingerprint=None,
        expires=None,
        can_sign=False,
        revoked=False,
        algorithm=None,
        length_bits=None,
    )


def signing_strength_advice(algorithm: str | None, length_bits: int | None) -> str | None:
    if (algorithm is None) or (length_bits is None):
        return None
    if (algorithm in _RSA_SIGNING_ALGORITHMS) and (length_bits < _RECOMMENDED_RSA_BITS):
        return f"Signing key is {length_bits} bit RSA, but {_RECOMMENDED_RSA_BITS} bits or more is recommended"
    if (algorithm in _EC_SIGNING_ALGORITHMS) and (length_bits < _RECOMMENDED_CURVE_BITS):
        return (
            f"Signing key uses a {length_bits} bit elliptic curve, but a curve of {_RECOMMENDED_CURVE_BITS} bits"
            " or more, such as P-384, is recommended"
        )
    return None


def signing_strength_shortfall(algorithm: str, length_bits: int | None) -> str | None:
    """Why a key is too weak to sign a release, or None where it is strong enough."""
    if algorithm == "dsa":
        return "DSA keys may no longer sign releases"
    if algorithm not in _RSA_SIGNING_ALGORITHMS:
        return None
    # A size we can't read is one we can't vouch for
    if length_bits is None:
        return "RSA key size could not be read"
    if length_bits < MINIMUM_SIGNING_BITS:
        return f"RSA key of {length_bits} bits is below the minimum of {MINIMUM_SIGNING_BITS} bits"
    return None


def slh_dsa_key(key: openpgp.packet.PublicKey | openpgp.packet.PublicSubkey) -> bool:
    return (algorithm_name(key) == SLH_DSA_SHAKE_256S) and (key.version == 6)


def slh_dsa_signed(signature: openpgp.packet.Signature) -> bool:
    return ALGORITHMS_BY_ID.get(signature.to_bytes()[2]) == SLH_DSA_SHAKE_256S


def user_id_texts(block: str) -> list[str]:
    texts = []
    for tag, body in _frames(_dearmored(block)):
        if tag != _USER_ID_TAG:
            continue
        try:
            texts.append(body.decode("utf-8"))
        except UnicodeDecodeError:
            texts.append(body.decode("latin-1"))
    return texts


def verify_file(
    signature: openpgp.composed.DetachedSignature, key: openpgp.composed.SignedPublicKey, path: str
) -> None:
    if not slh_dsa_signed(signature.signature):
        signature.verify_file(key, path)
        return
    if signature.signature.typ() != "binary":
        raise ValueError("SLH-DSA signatures must be binary signatures")
    with open(path, "rb") as handle:
        chunks = iter(lambda: handle.read(_SLH_DSA_CHUNK_SIZE), b"")
        _slh_dsa_verify(signature.signature, _slh_dsa_signer(key, signature.signature), chunks)


def _armored(data: bytes) -> str:
    versions: set[int] = set()
    for tag, _, body, end in _frame_offsets(data):
        if tag != _PRIMARY_KEY_TAG:
            continue
        if body == end:
            raise ValueError("The primary key packet is empty")
        versions.add(data[body])
    if not versions:
        raise ValueError("The block contains no primary key packet")
    output = io.StringIO()
    openpgp.armor.write(data, openpgp.armor.BlockType.PublicKey, output, include_checksum=versions != {6})
    return output.getvalue()


def _attribute_label(attribute: openpgp.packet.UserAttribute) -> str:
    kind = " ".join(part for part in (attribute.kind, attribute.image_format) if part)
    return f"{kind} ({len(attribute.data)} bytes)"


def _binding_revoked(
    signatures: list[openpgp.packet.Signature], fingerprint: str, key_id: str, timestamp: float
) -> bool:
    candidates = [
        signature
        for signature in signatures
        if _signature_is_self(signature, fingerprint, key_id)
        and (
            (signature.typ() in _CERTIFICATION_SIGNATURE_TYPES)
            or (signature.typ() == _CERTIFICATION_REVOCATION_SIGNATURE_TYPE)
        )
    ]
    active = [signature for signature in candidates if _signature_active(signature, timestamp)]
    if not active:
        return False
    latest = max(active, key=_revocation_preferring_order)
    return latest.typ() == _CERTIFICATION_REVOCATION_SIGNATURE_TYPE


def _binding_self_signatures(key: openpgp.composed.SignedPublicKey, timestamp: float) -> list[openpgp.packet.Signature]:
    self_fingerprint = key.fingerprint.lower()
    self_key_id = key.key_id.lower()
    active_users = [
        user
        for user in key.details.users
        if not _binding_revoked(user.signatures, self_fingerprint, self_key_id, timestamp)
    ]
    primary_users = [user for user in active_users if user.is_primary]
    chosen_users = primary_users or active_users
    binding_sigs: list[openpgp.packet.Signature] = []
    for user in chosen_users:
        binding_sigs.extend(
            signature
            for signature in user.signatures
            if _signature_is_self(signature, self_fingerprint, self_key_id)
            # A cert-revocation is self-issued too, but carries no expiry or key flags, so admitting it
            # here lets a revoked user id erase both for the whole key
            and (signature.typ() in _CERTIFICATION_SIGNATURE_TYPES)
        )
    return binding_sigs


def _can_sign(key: openpgp.packet.PublicKey | openpgp.packet.PublicSubkey) -> bool:
    return key.algorithm.can_sign() or slh_dsa_key(key)


def _certificate_groups(
    frames: list[tuple[int, bytes]],
) -> list[tuple[tuple[int, bytes], list[tuple[int, bytes]]]]:
    if (not frames) or (frames[0][0] != _PRIMARY_KEY_TAG):
        raise ValueError("The block does not begin with a primary key packet")
    groups = [(frames[0], [])]
    for frame in frames[1:]:
        if frame[0] == _PRIMARY_KEY_TAG:
            raise ValueError("The block holds more than one certificate")
        if frame[0] in (_USER_ID_TAG, _USER_ATTRIBUTE_TAG, _PUBLIC_SUBKEY_TAG):
            groups.append((frame, []))
        elif frame[0] not in _SKIPPABLE_PACKET_TAGS:
            groups[-1][1].append(frame)
    return groups


def _dearmored(text: str) -> bytes:
    lines = []
    in_data = False
    for line in text.splitlines()[1:]:
        stripped = line.strip()
        if not in_data:
            if stripped == "":
                in_data = True
            elif ":" not in stripped:
                in_data = True
                lines.append(stripped)
            continue
        if stripped.startswith("-----END"):
            break
        if stripped.startswith("="):
            continue
        lines.append(stripped)
    return base64.b64decode("".join(lines), validate=True)


def _declares_signing(signature: openpgp.packet.Signature | None) -> bool:
    # Every usable key carries a self-signature, so its absence means a key we can't read rather than
    # one which permits everything
    if signature is None:
        return False
    flags = signature.key_flags()
    # An absent key flags subpacket reads as every flag unset, which we can't tell apart from a key
    # declaring no capabilities at all. Older keys often declare nothing, so treat silence as
    # permission and only refuse a key which positively declares capabilities excluding signing
    declares_any = (
        flags.certify
        or flags.sign
        or flags.encrypt_communications
        or flags.encrypt_storage
        or flags.authenticate
        or flags.timestamping
    )
    if not declares_any:
        return True
    return flags.sign


def _direct_self_signatures(key: openpgp.composed.SignedPublicKey) -> list[openpgp.packet.Signature]:
    self_fingerprint = key.fingerprint.lower()
    self_key_id = key.key_id.lower()
    return [
        signature
        for signature in key.details.direct_signatures
        if _signature_is_self(signature, self_fingerprint, self_key_id)
    ]


def _earliest_self_certification(attached: list[tuple[int, bytes]], fingerprint: str, key_id: str) -> float:
    created_values = []
    for tag, body in attached:
        if tag != _SIGNATURE_TAG:
            continue
        signature = _parsed_signature(body)
        if (signature is None) or (signature.typ() not in _CERTIFICATION_SIGNATURE_TYPES):
            continue
        if not _signature_is_self(signature, fingerprint, key_id):
            continue
        created_values.append(signature.created() or 0)
    return min(created_values) if created_values else float("inf")


def _effective_self_signature(
    key: openpgp.composed.SignedPublicKey, timestamp: float
) -> openpgp.packet.Signature | None:
    direct = _latest_signature(_direct_self_signatures(key), timestamp)
    if key.version >= 6:
        return direct
    binding = _latest_signature(_binding_self_signatures(key, timestamp), timestamp)
    return binding if (binding is not None) else direct


def _emitted_section(
    head: tuple[int, bytes], attached: list[tuple[int, bytes]], fingerprint: str, key_id: str
) -> bytes:
    frames = [head, *_ordered_attachments(head, attached)]
    return b"".join(_framed(tag, body) for tag, body in frames)


def _emitted_sections(
    sections: dict[tuple[int, bytes], list[tuple[int, bytes]]],
    primary: tuple[int, bytes],
    fingerprint: str,
    key_id: str,
    with_primary: bool,
) -> bytes:
    frames = [primary] if with_primary else []
    frames.extend(_ordered_attachments(primary, sections.get(primary, [])))
    parts = [b"".join(_framed(tag, body) for tag, body in frames)]
    for tag in (_USER_ID_TAG, _USER_ATTRIBUTE_TAG, _PUBLIC_SUBKEY_TAG):
        section_heads = [head for head in sections if head[0] == tag]
        section_heads.sort(key=lambda head: _section_order(head, sections[head], fingerprint, key_id))
        parts.extend(_emitted_section(head, sections[head], fingerprint, key_id) for head in section_heads)
    return b"".join(parts)


def _fragment_or_none(placements: set[Placement], primary: tuple[int, bytes]) -> bytes | None:
    if not placements:
        return None
    return fragment_bytes(frozenset(placements), primary)


def _frame_offsets(data: bytes, limit: int | None = None) -> list[tuple[int, int, int, int]]:
    offsets = []
    offset = 0
    while offset < len(data):
        if (limit is not None) and (len(offsets) == limit):
            raise LimitError(f"More than {limit} packets in one block")
        ctb = data[offset]
        if not ctb & 0x80:
            raise ValueError(f"Invalid packet marker {ctb:#x} at offset {offset}")
        if ctb & 0x40:
            tag = ctb & 0x3F
            first = _octets(data, offset + 1, 1)[0]
            if first < 192:
                length, header = first, 2
            elif first < 224:
                length, header = ((first - 192) << 8) + _octets(data, offset + 2, 1)[0] + 192, 3
            elif first == 255:
                length, header = int.from_bytes(_octets(data, offset + 2, 4)), 6
            else:
                raise ValueError(f"Partial packet length at offset {offset}")
        else:
            tag = (ctb >> 2) & 0x0F
            kind = ctb & 0x03
            if kind == 3:
                raise ValueError(f"Indeterminate packet length at offset {offset}")
            sizes = {0: 1, 1: 2, 2: 4}[kind]
            length, header = int.from_bytes(_octets(data, offset + 1, sizes)), 1 + sizes
        end = offset + header + length
        if end > len(data):
            raise ValueError(f"Truncated packet at offset {offset}")
        offsets.append((tag, offset, offset + header, end))
        offset = end
    return offsets


def _framed(tag: int, body: bytes) -> bytes:
    length = len(body)
    if length < 192:
        header = bytes((0xC0 | tag, length))
    elif length < 8384:
        header = bytes((0xC0 | tag, ((length - 192) >> 8) + 192, (length - 192) & 0xFF))
    else:
        header = bytes((0xC0 | tag, 0xFF)) + length.to_bytes(4)
    return header + body


def _frames(data: bytes) -> list[tuple[int, bytes]]:
    return [(tag, bytes(data[body:end])) for tag, _, body, end in _frame_offsets(data)]


def _hashed_key(key: openpgp.packet.PublicKey | openpgp.packet.PublicSubkey) -> bytes:
    body = _frames(key.to_bytes())[0][1]
    return b"\x9b" + len(body).to_bytes(4) + body


def _identity_component(
    kind: ComponentKind,
    label: str,
    signatures: list[openpgp.packet.Signature],
    fingerprint: str,
    key_id: str,
    timestamp: float,
) -> Component:
    own, other = _signature_counts(signatures, fingerprint, key_id)
    return Component(kind, label, None, _binding_revoked(signatures, fingerprint, key_id, timestamp), own, other, None)


def _issuer_is_primary(
    key: openpgp.composed.SignedPublicKey,
    issuer_fingerprints: set[str],
    issuer_key_ids: set[str],
) -> bool:
    return (key.fingerprint.lower() in issuer_fingerprints) or (key.key_id.lower() in issuer_key_ids)


def _issuing_subkey(
    key: openpgp.composed.SignedPublicKey,
    issuer_fingerprints: set[str],
    issuer_key_ids: set[str],
) -> openpgp.composed.SignedPublicSubKey | None:
    for subkey in key.public_subkeys:
        if subkey.key.fingerprint.lower() in issuer_fingerprints:
            return subkey
        if subkey.key.key_id.lower() in issuer_key_ids:
            return subkey
    return None


def _key_component(
    kind: ComponentKind,
    facts: SigningKeyFacts,
    signature: openpgp.packet.Signature | None,
    signatures: list[openpgp.packet.Signature],
    fingerprint: str,
    key_id: str,
) -> Component:
    own, other = _signature_counts(signatures, fingerprint, key_id)
    return Component(kind, facts.fingerprint, _key_flags(signature), facts.revoked, own, other, facts)


def _key_flags(signature: openpgp.packet.Signature | None) -> str | None:
    if signature is None:
        return None
    flags = signature.key_flags()
    letters = (
        ("C", flags.certify),
        ("S", flags.sign),
        ("E", flags.encrypt_communications or flags.encrypt_storage),
        ("A", flags.authenticate),
    )
    return "".join(letter for letter, declared in letters if declared)


def _latest_binding_signature(
    subkey: openpgp.composed.SignedPublicSubKey, timestamp: float
) -> openpgp.packet.Signature | None:
    return _latest_signature(
        [signature for signature in subkey.signatures if signature.typ() == _SUBKEY_BINDING_SIGNATURE_TYPE], timestamp
    )


def _latest_signature(signatures: list[openpgp.packet.Signature], timestamp: float) -> openpgp.packet.Signature | None:
    valid = [signature for signature in signatures if _signature_active(signature, timestamp)]
    if not valid:
        return None
    return max(valid, key=lambda signature: (signature.created() or 0, signature.to_bytes()))


def _local_certification(signature: openpgp.packet.Signature) -> bool:
    typ = signature.typ()
    if (typ not in _CERTIFICATION_SIGNATURE_TYPES) and (typ != _CERTIFICATION_REVOCATION_SIGNATURE_TYPE):
        return False
    return signature.exportable_certification() is False


def _local_certification_frame(frame: tuple[int, bytes]) -> bool:
    tag, body = frame
    if tag != _SIGNATURE_TAG:
        return False
    signature = _parsed_signature(body)
    return (signature is not None) and _local_certification(signature)


def _octets(data: bytes, offset: int, count: int) -> bytes:
    taken = data[offset : offset + count]
    if len(taken) != count:
        raise ValueError(f"Truncated packet header at offset {offset}")
    return taken


def _ordered_attachments(head: tuple[int, bytes], attached: list[tuple[int, bytes]]) -> list[tuple[int, bytes]]:
    signatures: list[tuple[bytes, openpgp.packet.Signature]] = []
    opaques: list[tuple[int, bytes]] = []
    for tag, body in attached:
        signature = _parsed_signature(body) if (tag == _SIGNATURE_TAG) else None
        if signature is None:
            opaques.append((tag, body))
            continue
        signatures.append((body, signature))
    if head[0] == _PRIMARY_KEY_TAG:
        revocations = [pair for pair in signatures if pair[1].typ() == _KEY_REVOCATION_SIGNATURE_TYPE]
        others = [pair for pair in signatures if pair[1].typ() != _KEY_REVOCATION_SIGNATURE_TYPE]
        ordered = sorted(revocations, key=_signature_order) + sorted(others, key=_signature_order)
    else:
        ordered = sorted(signatures, key=_signature_order)
    return [*[(_SIGNATURE_TAG, body) for body, _ in ordered], *sorted(opaques)]


def _parsed_signature(body: bytes) -> openpgp.packet.Signature | None:
    try:
        value = openpgp.packet.Packet.from_bytes(_framed(_SIGNATURE_TAG, body)).value
    except Exception:
        return None
    return value if isinstance(value, openpgp.packet.Signature) else None


def _primary_is_revoked(key: openpgp.composed.SignedPublicKey) -> bool:
    primary = key.primary_key
    for signature in key.details.revocation_signatures:
        if signature.typ() != _KEY_REVOCATION_SIGNATURE_TYPE:
            continue
        if _revocation_verifies(signature, primary):
            return True
    return False


def _revocation_preferring_order(signature: openpgp.packet.Signature) -> tuple[float, bool, bytes]:
    is_revocation = signature.typ() == _CERTIFICATION_REVOCATION_SIGNATURE_TYPE
    return (signature.created() or 0, is_revocation, signature.to_bytes())


def _revocation_verifies(signature: openpgp.packet.Signature, primary: openpgp.packet.PublicKey) -> bool:
    # A revocation only counts once we've checked the primary key actually made it. An unsigned or
    # forged revocation packet must not block a key, or anyone could deny a project its releases just
    # by dropping one into a KEYS file. A designated-revoker revocation is signed by someone other than
    # the primary, so it won't verify here and reads as not revoked, which is conservative and rare
    # enough to leave for now
    try:
        _verify_key(signature, primary)
    except ValueError:
        return False
    return True


def _section_order(
    head: tuple[int, bytes], attached: list[tuple[int, bytes]], fingerprint: str, key_id: str
) -> tuple[float, bytes]:
    tag, body = head
    if tag != _PUBLIC_SUBKEY_TAG:
        return (_earliest_self_certification(attached, fingerprint, key_id), body)
    try:
        value = openpgp.packet.Packet.from_bytes(_framed(tag, body)).value
    except Exception:
        return (float("inf"), body)
    if not isinstance(value, openpgp.packet.PublicSubkey):
        return (float("inf"), body)
    return (value.created_at, body)


def _signature_active(signature: openpgp.packet.Signature, timestamp: float) -> bool:
    created = signature.created() or 0
    if created > timestamp:
        return False
    expiration = signature.signature_expiration_time()
    if not expiration:
        return True
    return (created + expiration) > timestamp


def _signature_counts(signatures: list[openpgp.packet.Signature], fingerprint: str, key_id: str) -> tuple[int, int]:
    own = sum(1 for signature in signatures if _signature_is_self(signature, fingerprint, key_id))
    return own, len(signatures) - own


def _signature_is_self(signature: openpgp.packet.Signature, self_fingerprint: str, self_key_id: str) -> bool:
    fingerprints = {fingerprint.lower() for fingerprint in signature.issuer_fingerprint()}
    key_ids = {key_id.lower() for key_id in signature.issuer_key_id()}
    return (self_fingerprint in fingerprints) or (self_key_id in key_ids)


def _signature_order(pair: tuple[bytes, openpgp.packet.Signature]) -> tuple[float, str, bytes]:
    body, signature = pair
    return (signature.created() or 0, signature.typ() or "", body)


def _slh_dsa_signer(
    key: openpgp.composed.SignedPublicKey, signature: openpgp.packet.Signature
) -> openpgp.packet.PublicKey | openpgp.packet.PublicSubkey:
    fingerprints = {fingerprint.lower() for fingerprint in signature.issuer_fingerprint()}
    key_ids = {key_id.lower() for key_id in signature.issuer_key_id()}
    subkey = _issuing_subkey(key, fingerprints, key_ids)
    if subkey is None:
        return key.primary_key
    _verify_bindings(key.primary_key, subkey)
    return subkey.key


def _slh_dsa_verify(
    signature: openpgp.packet.Signature,
    key: openpgp.packet.PublicKey | openpgp.packet.PublicSubkey,
    data: Iterable[bytes],
) -> None:
    hash_algorithm = signature.hash_algorithm()
    salt = signature.salt() or b""
    if (not slh_dsa_key(key)) or (hash_algorithm is None) or (len(salt) != hash_algorithm.salt_len()):
        raise ValueError("Expected a v6 SLH-DSA-SHAKE-256s key and signature")
    digest = hashlib.new(hash_algorithm.value.replace("-", "_"), salt)
    if digest.digest_size < _SLH_DSA_MINIMUM_DIGEST_SIZE:
        raise ValueError("SLH-DSA signatures must use a hash of at least 256 bits")
    for chunk in data:
        digest.update(chunk)
    body = signature.to_bytes()
    hashed = 8 + int.from_bytes(body[4:8])
    digest.update(body[:hashed] + b"\x06\xff" + hashed.to_bytes(4))
    message = digest.digest()
    if message[:2] != signature.signed_hash_value():
        raise ValueError("SLH-DSA signature does not match its hash prefix")
    public = sealing.PUBLIC_PREFIX + key.public_params.to_bytes()
    sealing.verify_message(public, body[-sealing.SIGNATURE_SIZE :], message)


def _subkey_expires_at(
    subkey: openpgp.composed.SignedPublicSubKey,
    signature: openpgp.packet.Signature | None,
) -> datetime.datetime | None:
    if signature is None:
        return None
    key_expiration_seconds = signature.key_expiration_time()
    if not key_expiration_seconds:
        return None
    # Subkey expiration counts from the subkey's own creation, not the primary's
    return datetime.datetime.fromtimestamp(subkey.key.created_at + key_expiration_seconds, tz=datetime.UTC)


def _subkey_is_revoked(primary: openpgp.packet.PublicKey, subkey: openpgp.composed.SignedPublicSubKey) -> bool:
    # As with the primary, only a revocation the primary actually made counts, so a forged
    # subkey-revocation can't be used to block a key. The revocation can share a timestamp with the
    # binding it kills, so a verifying one is enough on its own without weighing the two dates
    for signature in subkey.signatures:
        if signature.typ() != _SUBKEY_REVOCATION_SIGNATURE_TYPE:
            continue
        try:
            _verify_subkey_binding(signature, primary, subkey.key)
        except ValueError:
            continue
        return True
    return False


def _verify_bindings(primary: openpgp.packet.PublicKey, subkey: openpgp.composed.SignedPublicSubKey) -> None:
    if not subkey.signatures:
        raise ValueError("Subkey has no binding signature")
    for signature in subkey.signatures:
        _verify_subkey_binding(signature, primary, subkey.key)
        if not signature.key_flags().sign:
            continue
        back_signature = signature.embedded_signature()
        if back_signature is None:
            raise ValueError("Signing subkey has no back signature")
        _slh_dsa_verify(back_signature, subkey.key, [_hashed_key(primary), _hashed_key(subkey.key)])


def _verify_key(signature: openpgp.packet.Signature, primary: openpgp.packet.PublicKey) -> None:
    if not slh_dsa_signed(signature):
        signature.verify_key(primary)
        return
    _slh_dsa_verify(signature, primary, [_hashed_key(primary)])


def _verify_subkey_binding(
    signature: openpgp.packet.Signature, primary: openpgp.packet.PublicKey, subkey: openpgp.packet.PublicSubkey
) -> None:
    if not slh_dsa_signed(signature):
        signature.verify_subkey_binding(primary, subkey)
        return
    _slh_dsa_verify(signature, primary, [_hashed_key(primary), _hashed_key(subkey)])
