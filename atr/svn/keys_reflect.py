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

"""
Reflect external KEYS file changes seen in dist SVN back into ATR.

For a committee set to REFLECT mode, SVN is the source of truth for its KEYS file. When the dist
watcher sees a commit touch that file, we read the new content and hand it to the reflection service,
which brings ATR's keys into line. ATR never pushes in this mode, so there's no loop to guard against.
"""

import asyncio
import pathlib
import shutil
import tempfile
import urllib.parse
from typing import Final

import aiofiles

import atr.constants as constants
import atr.db as db
import atr.log as log
import atr.models.sql as sql
import atr.paths as paths
import atr.storage as storage
import atr.svn as svn
import atr.svn.dist as dist
import atr.util as util

_KEYS_BY_RELEASE: Final[frozenset[str]] = frozenset({"dubbo", "manifoldcf", "seatunnel", "subversion", "tomcat"})
_KEYS_BY_SUBPROJECT: Final[frozenset[str]] = frozenset(
    {
        "activemq",
        "axis",
        "bookkeeper",
        "db",
        "gluten",
        "hadoop",
        "lucene",
        "ponymail",
        "tomcat",
        "ws",
        "xalan",
        "xerces",
        "xmlgraphics",
    }
)
_KEYS_FILENAME: Final[str] = "KEYS"
_MULTIPLE_KEYS_FILES: Final[frozenset[str]] = _KEYS_BY_RELEASE | _KEYS_BY_SUBPROJECT


async def check_commit(commit: dict) -> None:
    changed = commit.get("changed", {})
    revision = _revision_number(commit.get("id"))
    if (not isinstance(changed, dict)) or (revision is None):
        return
    keys_changed = {path: info for path, info in changed.items() if _is_keys(str(path))}
    committer = str(commit.get("committer", ""))
    for committee_key in sorted(_committees_with_keys_change(keys_changed)):
        await _check_one(committee_key, revision, committer)


async def reflect_commit(commit: dict) -> None:
    if str(commit.get("committer", "")) == svn.ASF_TOOL:
        # Our own KEYS publishes are already in step with the database
        return
    changed = commit.get("changed", {})
    if not isinstance(changed, dict):
        return
    candidates = _committees_with_keys_change(changed)
    if not candidates:
        return

    revision = _revision_number(commit.get("id"))
    # Resolve to committees actually in reflect mode, and build each read URL while the committee is
    # attached, so the export below doesn't touch a detached row.
    targets: list[tuple[str, str]] = []
    async with db.session() as data:
        for committee_key in sorted(candidates):
            committee = await data.committee(key=committee_key).get()
            if (committee is None) or (committee.keys_mode is not sql.KeysMode.REFLECT):
                continue
            targets.append((committee_key, util.svn_publish_internal_url(committee, None)))

    for committee_key, base_url in targets:
        await _reflect_one(committee_key, base_url, revision)


async def reflect_committee(committee_key: str) -> None:
    async with db.session() as data:
        committee = await data.committee(key=committee_key).get()
        if (committee is None) or (committee.keys_mode is not sql.KeysMode.REFLECT):
            return
        base_url = util.svn_publish_internal_url(committee, None)
    await _reflect_one(committee_key, base_url, revision=None)


async def _check_one(committee_key: str, revision: int, committer: str) -> None:
    try:
        async with db.session() as data:
            committee = await data.committee(key=committee_key).get()
            if committee is None:
                return
            base_url = util.svn_publish_internal_url(committee, None)
        before = await _read_keys_files_before(committee_key, base_url, revision)
        after = await _read_keys_files(committee_key, base_url, revision)
        async with storage.write_as_system(storage.WriteAsKeysReflectionService) as service:
            await service.check_committee_keys(committee_key, revision, committer, before, after)
    except Exception:
        log.exception(f"keys check: could not check the r{revision} KEYS change for {committee_key}")


def _committees_with_keys_change(changed: dict) -> set[str]:
    # Committees whose canonical KEYS file this commit added or changed. The file lives at
    # release/<committee>/KEYS for a TLP and release/incubator/<podling>/KEYS for a podling. A pure
    # deletion is left alone, so a KEYS file removed in SVN can't silently wipe a committee's keys.
    committees: set[str] = set()
    for raw_path, info in changed.items():
        path = str(raw_path)
        if not path.startswith(dist.RELEASE_PREFIX):
            continue
        parts = path.removeprefix(dist.RELEASE_PREFIX).split("/")
        if parts[0] in _MULTIPLE_KEYS_FILES:
            committees.add(parts[0])
            continue
        flags = str(info.get("flags", "")) if isinstance(info, dict) else ""
        if flags.startswith("D"):
            continue
        if (len(parts) == 2) and (parts[1] == _KEYS_FILENAME):
            committees.add(parts[0])
        elif (len(parts) == 3) and (parts[0] == dist.INCUBATOR_AREA) and (parts[2] == _KEYS_FILENAME):
            committees.add(parts[1])
    return committees


def _is_keys(path: str) -> bool:
    name = path.rpartition("/")[2]
    return (name == _KEYS_FILENAME) or name.endswith(f".{_KEYS_FILENAME}")


async def _read_keys_files(committee_key: str, base_url: str, revision: int | None) -> dict[str, str]:
    paths = [_KEYS_FILENAME]
    if committee_key in _MULTIPLE_KEYS_FILES:
        if revision is None:
            revision = (await svn.SvnInfo.from_url(base_url)).revision_number
        paths = [path for path in await svn.list_files(base_url, revision) if _is_keys(path)]
    keys_files: dict[str, str] = {}
    for path in paths:
        keys_text = await _export_keys(f"{base_url}/{urllib.parse.quote(path)}", revision)
        if keys_text is None:
            continue
        keys_files[path] = keys_text
    return keys_files


async def _read_keys_files_before(committee_key: str, base_url: str, revision: int) -> dict[str, str]:
    try:
        return await _read_keys_files(committee_key, base_url, revision - 1)
    except svn.CommandExecutionError as e:
        if svn.path_missing_error(e):
            return {}
        raise


def _revision_number(value: object) -> int | None:
    return int(value) if isinstance(value, int) or (isinstance(value, str) and value.isdigit()) else None


async def _reflect_one(committee_key: str, base_url: str, revision: int | None) -> None:
    try:
        keys_files = await _read_keys_files(committee_key, base_url, revision)
    except Exception:
        log.exception(f"reflect: could not read KEYS for {committee_key} from SVN")
        return
    if not keys_files:
        log.warning(f"reflect: found no KEYS file for {committee_key} in SVN")
        return
    try:
        async with storage.write_as_system(storage.WriteAsKeysReflectionService) as service:
            result = await service.reflect_committee_keys(committee_key, keys_files)
    except Exception:
        log.exception(f"reflect: could not apply KEYS changes for {committee_key}")
        return
    log.info(
        f"reflect: {committee_key} KEYS synced from SVN - "
        f"added {result.added}, removed {result.removed}, flagged {result.flagged}, cleared {result.cleared}"
        + (f", {result.errors} failed to parse" if result.errors else "")
        + ("" if result.reliable else " (removals skipped: KEYS file did not parse)")
    )


async def _export_keys(keys_url: str, revision: int | None) -> str | None:
    temp_dir = await asyncio.to_thread(tempfile.mkdtemp, dir=paths.get_tmp_dir())
    try:
        destination = pathlib.Path(temp_dir) / _KEYS_FILENAME
        await svn.export(keys_url, revision, destination)
        if await asyncio.to_thread(destination.is_symlink):
            return None
        size = (await asyncio.to_thread(destination.stat)).st_size
        if size > constants.KEYS_FILE_LIMIT_BYTES:
            raise ValueError(f"The KEYS file is {size} bytes, larger than {constants.KEYS_FILE_LIMIT_BYTES}")
        async with aiofiles.open(destination, encoding="utf-8", errors="replace") as f:
            return await f.read()
    finally:
        await asyncio.to_thread(shutil.rmtree, temp_dir, ignore_errors=True)
