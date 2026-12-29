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
from typing import Any, Final

import pytest

import atr.get.keys as keys
import atr.get.report as report
import atr.models.sql as sql

_COMMITTEE: Final = sql.Committee(key="example", name="Example")
_KEYS_URL: Final = "https://downloads.apache.org/example/KEYS"
_PRIMARY: Final = "a" * 40
_SUBKEY: Final = "b" * 40
_KEY_LINK: Final = f'<a href="/{keys.details.endpoint}/{_PRIMARY}" target="_blank" rel="noopener">'


@pytest.fixture(autouse=True)
def key_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(report.util, "as_url", lambda view, fingerprint: f"/{view.endpoint}/{fingerprint}")


def test_signature_note_names_the_owner_and_uploaders() -> None:
    result = sql.CheckResult(message="Mismatch", data={"uploader_uids": ["example.one", "example.two"]})
    expected = "Mismatch. The key belongs to example.signer, but example.one and example.two uploaded the file."
    assert report._signature_note(result, _certificate()) == expected
    result.data["uploader_uids"].append("example.signer")
    assert report._signature_note(result, _certificate()) == "Mismatch"


@pytest.mark.parametrize(
    ("data", "key_id", "algorithm"),
    [
        ({"fingerprint": _SUBKEY, "certificate_fingerprint": _PRIMARY}, _PRIMARY[:16], "Ed25519 + SHA-512"),
        ({"fingerprint": _PRIMARY}, _SUBKEY[:16].upper(), "Ed25519 + SHA-512"),
        ({"fingerprint": _PRIMARY}, _PRIMARY[:16], "RSA 4096 + SHA-512"),
        ({"error_kind": "key_expired"}, _SUBKEY[:16], "Ed25519 + SHA-512"),
        ({"error_kind": "unidentified_key"}, _PRIMARY[:16], "SHA-512 (key type not known)"),
    ],
)
def test_signature_table_describes_the_key_which_signed(data: dict[str, Any], key_id: str, algorithm: str) -> None:
    debug_info = _debug_info(key_id=key_id, pubkey_fingerprint=_PRIMARY, username="signer@example.org")
    rows = _rows({**data, "debug_info": debug_info}, _certificate(), ["example.signer"])
    assert rows["Signed file"] == "<code>example.tar.gz</code>"
    assert rows["Signed at"] == '<time datetime="2026-12-25T06:58:05Z">2026-12-25 06:58:05 UTC</time>'
    assert rows["Algorithm"] == algorithm
    assert rows["Name on key"] == "Example Signer &lt;signer@example.org&gt;"
    assert rows["Key owned by ASF UID"] == "example.signer, who also uploaded the file"
    assert rows["Fingerprint"] == f'<code class="text-break">{_KEY_LINK}{_PRIMARY.upper()}</a></code>'
    subkey = f'<code class="text-break">{_KEY_LINK}{_SUBKEY.upper()}</a></code>'
    assert rows.get("Subkey used") == (subkey if algorithm.startswith("Ed25519") else None)
    assert f'href="{_KEYS_URL}#:~:text={_PRIMARY.upper()}"' in rows["Get this key"]


def test_signature_table_for_an_automated_key() -> None:
    certificate = _certificate()
    certificate.apache_uid = None
    debug_info = _debug_info(pubkey_fingerprint=_PRIMARY)
    data = {"fingerprint": _PRIMARY, "certificate_fingerprint": _PRIMARY, "debug_info": debug_info}
    rows = _rows(data, certificate, ["example.uploader"])
    assert list(rows) == ["Signed file", "Signed at", "Algorithm", "Name on key", "Fingerprint", "Get this key"]
    assert rows["Algorithm"] == "RSA 4096 + SHA-512"


def test_signature_table_for_an_unknown_key() -> None:
    debug_info = _debug_info(key_id="0123456789abcdef", timestamp="1798181885", hash_algorithm="Not available")
    rows = _rows({"error_kind": "unknown_key", "debug_info": debug_info}, None, [])
    assert list(rows) == ["Signed file", "Signed at", "Key ID", "Committee keys, for reference"]
    assert rows["Key ID"] == "<code>0123456789ABCDEF</code>, which ATR doesn&#39;t hold for the Example committee"


def test_signature_table_without_the_certificate() -> None:
    debug_info = _debug_info(pubkey_fingerprint=_PRIMARY)
    data = {"fingerprint": _SUBKEY, "certificate_fingerprint": _PRIMARY, "debug_info": debug_info}
    rows = _rows(data, None, ["example.signer"])
    assert rows["Algorithm"] == "SHA-512 (key type not known)"
    assert rows["Fingerprint"] == f'<code class="text-break">{_PRIMARY.upper()}</code>'
    assert rows["Subkey used"] == f'<code class="text-break">{_SUBKEY.upper()}</code>'
    assert f'href="{_KEYS_URL}"' in rows["Committee keys, for reference"]


def _certificate() -> sql.SigningCertificate:
    created = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    primary = sql.SigningKey(
        fingerprint=_PRIMARY, key_id=_PRIMARY[:16], algorithm=1, length=4096, created=created, is_primary=True
    )
    subkey = sql.SigningKey(fingerprint=_SUBKEY, key_id=_SUBKEY[:16], algorithm=22, length=256, created=created)
    return sql.SigningCertificate(
        fingerprint=_PRIMARY,
        apache_uid="example.signer",
        primary_declared_uid="Example Signer <signer@example.org>",
        signing_keys=[primary, subkey],
    )


def _debug_info(**known: str) -> dict[str, Any]:
    unknown = dict.fromkeys(("key_id", "pubkey_fingerprint", "username"), "Not available")
    return {**unknown, "timestamp": 1798181885, "hash_algorithm": "sha512", **known}


def _rows(data: dict[str, Any], certificate: sql.SigningCertificate | None, uploaders: list[str]) -> dict[str, str]:
    table = report._signature_table(data, certificate, _COMMITTEE, "dir/example.tar.gz", uploaders)
    cells = str(table).split("</th><td>")
    return {cells[i].rsplit(">", 1)[1]: cells[i + 1].split("</td>")[0] for i in range(len(cells) - 1)}
