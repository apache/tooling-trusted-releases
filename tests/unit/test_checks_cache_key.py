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

import pathlib
import unittest.mock as mock

import pytest

import atr.attestable as attestable
import atr.models.attestable
import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths
import atr.rat_excludes as rat_excludes
import atr.tasks.checks as checks
import atr.tasks.checks.paths
import atr.tasks.checks.rat as rat


async def test_embargoed_releases_do_not_share_check_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(paths, "get_attestable_dir", lambda: safe.StatePath(tmp_path))

    public_keys = [await _cache_key(project_key, expedited=False) for project_key in ("one", "two")]
    embargoed_keys = [await _cache_key(project_key, expedited=True) for project_key in ("three", "four")]

    assert public_keys[0] == public_keys[1]
    assert public_keys[0] not in embargoed_keys
    assert embargoed_keys[0] != embargoed_keys[1]


async def test_rat_excludes_url_is_fetched_only_in_rat_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = mock.AsyncMock(return_value=b"*.txt")
    monkeypatch.setattr(rat_excludes, "fetch", fetch)

    fetched = {}
    for mode in sql.LicenseCheckMode:
        policy = sql.ReleasePolicy(license_check_mode=mode, rat_excludes_url="https://www.apache.org/.rat-excludes")
        release = sql.Release(key="one-1.0", project_key="one", version="1.0", release_policy=policy)
        extra_args = await checks.resolve_extra_args(["rat_excludes_hash"], release)
        fetched[mode.value] = bool(extra_args["rat_excludes_hash"])

    assert fetched == {"RAT": True, "Lightweight": False, "Pre-checked": False}
    assert fetch.await_count == 1


async def test_snapshot_with_the_former_both_mode_reads_as_rat(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = atr.models.attestable.AttestableV2(policy={"license_check_mode": "Both"})
    monkeypatch.setattr(attestable, "load", mock.AsyncMock(return_value=snapshot))

    cache_key = await checks.resolve_cache_key(
        rat.check,
        rat.CHECK_VERSION,
        rat.INPUT_POLICY_KEYS,
        sql.Release(key="one-1.0", project_key="one", version="1.0"),
        safe.RevisionNumber("00001"),
        ignore_path=True,
    )

    assert cache_key is not None
    assert cache_key["license_check_mode"] == sql.LicenseCheckMode.RAT


async def _cache_key(project_key: str, *, expedited: bool) -> dict[str, object] | None:
    release = sql.Release(
        key=f"{project_key}-1.0",
        project_key=project_key,
        version="1.0",
        phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
        expedited=expedited,
        release_policy=sql.ReleasePolicy(),
    )
    return await checks.resolve_cache_key(
        atr.tasks.checks.paths.check,
        atr.tasks.checks.paths.CHECK_VERSION,
        atr.tasks.checks.paths.INPUT_POLICY_KEYS,
        release,
        safe.RevisionNumber("00001"),
        {"is_podling": False, "all_files": [], "release_version": "1.0"},
        ignore_path=True,
    )
