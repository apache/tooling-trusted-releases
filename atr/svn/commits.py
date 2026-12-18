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

from typing import Any, Final

import atr.constants as constants
import atr.log as log
import atr.svn.catalog as catalog
import atr.svn.keys_reflect as keys_reflect
import atr.tasks as tasks

# Dist commits arrive with pubsub_path like /svn/dist/<area>/commit; the changed
# paths inside the commit are relative to the repo root (release/httpd/...), so the
# dev-vs-release split happens on those, not here. Trailing slash so we don't also
# match a /svn/distribution-style repo.
_DIST_PUBSUB_PREFIX: Final[str] = "/svn/dist/"
# The Incubator's record of podlings, in the main ASF repository
_PODLINGS_XML_PATH: Final[str] = "incubator/public/trunk/content/podlings.xml"


async def handle(payload: dict) -> str | None:
    if _touches_podlings(payload):
        # The commit only says that podlings.xml changed, so run the whole metadata update as a
        # one-off, which leaves the daily schedule as it is
        log.info(f"podlings.xml changed in r{payload['commit'].get('id')}, queueing a metadata update")
        await tasks.metadata_update(constants.SYSTEM_SERVICE_UID)
        return None
    pubsub_path = str(payload.get("pubsub_path", ""))
    if not pubsub_path.startswith(_DIST_PUBSUB_PREFIX):
        return None
    commit = payload.get("commit", {})
    if not isinstance(commit, dict):
        return "Commit in SVN pubsub payload is not an object"
    # Log every dist commit we accept, so a deploy can confirm the prefix above
    # actually matches dist commits even when a commit catalogues nothing.
    changed = commit.get("changed", {})
    paths = len(changed) if isinstance(changed, dict) else 0
    log.info(f"dist commit r{commit.get('id')} by {commit.get('committer')}: {paths} changed paths")
    await catalog.catalogue_commit(commit)
    await keys_reflect.check_commit(commit)
    await keys_reflect.reflect_commit(commit)


def _touches_podlings(payload: dict[str, Any]) -> bool:
    # Changed paths are relative to the repository root, and no dist path starts with incubator/public,
    # so the path alone is enough without checking which repository the commit came from. A deletion
    # counts too: the metadata update will then fail to fetch the file, which is what we want to hear
    commit = payload.get("commit")
    if not isinstance(commit, dict):
        return False
    changed = commit.get("changed")
    if not isinstance(changed, dict):
        return False
    return _PODLINGS_XML_PATH in changed
