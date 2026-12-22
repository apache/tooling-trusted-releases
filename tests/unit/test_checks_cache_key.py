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

import pytest

import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths
import atr.tasks.checks as checks
import atr.tasks.checks.paths


async def test_embargoed_releases_do_not_share_check_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(paths, "get_attestable_dir", lambda: safe.StatePath(tmp_path))

    public_keys = [await _cache_key(project_key, expedited=False) for project_key in ("one", "two")]
    embargoed_keys = [await _cache_key(project_key, expedited=True) for project_key in ("three", "four")]

    assert public_keys[0] == public_keys[1]
    assert public_keys[0] not in embargoed_keys
    assert embargoed_keys[0] != embargoed_keys[1]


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
