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

import unittest.mock as mock

import pytest

import atr.storage.writers.keys as keys
import atr.svn.keys_reflect as keys_reflect
import tests.unit.pgp_fixtures as pgp_fixtures


def _plan(
    present: set[str], linked: set[str], in_use: set[str], flagged: set[str] | None = None
) -> keys._ReflectionPlan:
    return keys._reflection_plan(
        present=frozenset(present),
        linked=frozenset(linked),
        in_use=frozenset(in_use),
        flagged=frozenset(flagged or set()),
    )


def test_keys_present_in_both_are_left_untouched():
    plan = _plan(present={"a"}, linked={"a"}, in_use=set())
    assert plan.to_remove == frozenset()
    assert plan.to_flag == frozenset()
    assert plan.to_clear == frozenset()


def test_key_absent_from_svn_and_unused_is_removed():
    plan = _plan(present=set(), linked={"a"}, in_use=set())
    assert plan.to_remove == frozenset({"a"})
    assert plan.to_flag == frozenset()


def test_key_absent_from_svn_but_in_use_is_flagged_not_removed():
    plan = _plan(present=set(), linked={"a"}, in_use={"a"})
    assert plan.to_remove == frozenset()
    assert plan.to_flag == frozenset({"a"})


def test_in_use_key_already_flagged_is_not_flagged_again():
    plan = _plan(present=set(), linked={"a"}, in_use={"a"}, flagged={"a"})
    assert plan.to_flag == frozenset()
    assert plan.to_remove == frozenset()


def test_flag_is_cleared_when_a_key_returns_to_svn():
    plan = _plan(present={"a"}, linked={"a"}, in_use={"a"}, flagged={"a"})
    assert plan.to_clear == frozenset({"a"})
    assert plan.to_flag == frozenset()
    assert plan.to_remove == frozenset()


def test_new_key_only_in_svn_does_not_appear_in_any_removal_set():
    plan = _plan(present={"a", "b"}, linked={"a"}, in_use=set())
    assert plan.to_remove == frozenset()
    assert plan.to_flag == frozenset()
    assert plan.to_clear == frozenset()


def test_tlp_keys_change_names_the_committee():
    changed = {"release/httpd/KEYS": {"flags": "U"}}
    assert keys_reflect._committees_with_keys_change(changed) == {"httpd"}


def test_podling_keys_change_names_the_podling():
    changed = {"release/incubator/somepodling/KEYS": {"flags": "A"}}
    assert keys_reflect._committees_with_keys_change(changed) == {"somepodling"}


def test_deleted_keys_file_is_not_reflected():
    changed = {"release/httpd/KEYS": {"flags": "D"}}
    assert keys_reflect._committees_with_keys_change(changed) == set()


def test_any_change_under_a_multiple_keys_committee_names_it():
    changed = {
        "release/tomcat/tomcat-9/v9.0.126/": {"flags": "A"},
        "release/subversion/subversion-1.14.5.KEYS": {"flags": "D"},
    }
    assert keys_reflect._committees_with_keys_change(changed) == {"subversion", "tomcat"}


def test_keys_files_are_matched_by_name():
    assert keys_reflect._is_keys("KEYS")
    assert keys_reflect._is_keys("tomcat-9/v9.0.125/KEYS")
    assert keys_reflect._is_keys("subversion-1.15.0.KEYS")
    assert not keys_reflect._is_keys("KEYS.old")
    assert not keys_reflect._is_keys("subversion-1.15.0.tar.gz")


def test_non_keys_and_subproject_keys_paths_are_ignored():
    changed = {
        "release/httpd/httpd-2.4.1.tar.gz": {"flags": "A"},
        "release/httpd/subproject/KEYS": {"flags": "A"},
        "dev/httpd/KEYS": {"flags": "A"},
    }
    assert keys_reflect._committees_with_keys_change(changed) == set()


async def test_export_keys_refuses_a_file_over_the_byte_limit(monkeypatch, tmp_path) -> None:
    written = {}

    async def export(_url: str, _revision: int | None, destination) -> None:
        destination.write_bytes(written["data"])

    monkeypatch.setattr(keys_reflect.constants, "KEYS_FILE_LIMIT_BYTES", 8)
    monkeypatch.setattr(keys_reflect.paths, "get_tmp_dir", lambda: tmp_path)
    monkeypatch.setattr(keys_reflect.svn, "export", export)

    written["data"] = b"x\r\nx" * 2
    assert await keys_reflect._export_keys("svn://dist/release/alpha/KEYS", None) == "x\nx" * 2
    written["data"] = b"x" * 9
    with pytest.raises(ValueError, match="9 bytes, larger than 8"):
        await keys_reflect._export_keys("svn://dist/release/alpha/KEYS", None)


async def test_export_keys_skips_a_symlink(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(keys_reflect.paths, "get_tmp_dir", lambda: tmp_path)
    monkeypatch.setattr(keys_reflect.svn, "export", _export_symlink)

    assert await keys_reflect._export_keys("svn://dist/release/xerces/j/KEYS", None) is None


async def test_export_keys_tolerates_prose_that_is_not_utf8(monkeypatch, tmp_path) -> None:
    block = pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC

    async def export(_url: str, _revision: int | None, destination) -> None:
        destination.write_bytes(b"Ren\xe9 <r@example.org>\r\n" + block.encode())

    monkeypatch.setattr(keys_reflect.paths, "get_tmp_dir", lambda: tmp_path)
    monkeypatch.setattr(keys_reflect.svn, "export", export)

    text = await keys_reflect._export_keys("svn://dist/release/alpha/KEYS", None)

    assert text.startswith("Ren\ufffd <r@example.org>\n")
    assert keys_reflect.util.parse_key_blocks(text) == [block.rstrip("\n")]


async def test_read_keys_files_before_a_new_keys_file_is_empty(monkeypatch) -> None:
    missing = keys_reflect.svn.CommandExecutionError(1, "svn: E160013: path not found")
    monkeypatch.setattr(keys_reflect, "_read_keys_files", mock.AsyncMock(side_effect=missing))

    assert await keys_reflect._read_keys_files_before("alpha", "svn://dist/release/alpha", 2) == {}


async def test_reflect_one_applies_nothing_without_a_keys_file(monkeypatch) -> None:
    listing = ["KEYS.old", "v9.0.125/apache-tomcat-9.0.125.tar.gz"]
    write_as_system = mock.Mock()
    monkeypatch.setattr(keys_reflect.svn, "list_files", mock.AsyncMock(return_value=listing))
    monkeypatch.setattr(keys_reflect.storage, "write_as_system", write_as_system)

    await keys_reflect._reflect_one("tomcat", "svn://dist/release/tomcat", 1)

    write_as_system.assert_not_called()


async def _export_symlink(_url: str, _revision: int | None, destination) -> None:
    destination.symlink_to("binaries/KEYS")
