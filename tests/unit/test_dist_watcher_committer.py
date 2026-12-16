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
import unittest.mock as mock
from typing import Final

import pytest

import atr.models.safe as safe
import atr.storage.writers.release as release
import atr.svn.catalog as catalog

_DATE: Final[datetime.datetime] = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)


@pytest.mark.asyncio
async def test_each_catalogued_file_is_put_down_to_the_commit_and_its_committer() -> None:
    resolved = catalog.ResolvedRelease(
        safe.ProjectKey("alpha"),
        safe.VersionKey("1.0.0"),
        [
            release.ArtifactInput(
                "apache-alpha-1.0.0.tar.gz", "source", "alpha/1.0.0", "apache-alpha-1.0.0.tar.gz.asc"
            ),
            release.ArtifactInput("apache-alpha-1.0.0-bin.tar.gz", "binary", "alpha/1.0.0"),
        ],
    )
    wadcs = mock.MagicMock()
    wadcs.release_catalogue_release = mock.AsyncMock(return_value=None)
    wadcs.checks_dist_queue = mock.AsyncMock()

    seen, _retired = await catalog._apply_changes(wadcs, [resolved], [], [], _DATE, 88700, "alice")

    (_project_key, _version_key, _released, artifacts) = wadcs.release_catalogue_release.await_args.args
    assert [(a.artifact_path, a.svn_revision, a.svn_committer) for a in artifacts] == [
        ("apache-alpha-1.0.0.tar.gz", 88700, "alice"),
        ("apache-alpha-1.0.0-bin.tar.gz", 88700, "alice"),
    ]
    # The pairing the watcher made is kept
    assert artifacts[0].signature_path == "apache-alpha-1.0.0.tar.gz.asc"
    assert [list(release_seen.artifacts) for release_seen in seen] == [artifacts]
    # A release catalogued from dist is queued for checking
    wadcs.checks_dist_queue.assert_awaited_once_with(safe.ProjectKey("alpha"), safe.VersionKey("1.0.0"))


def test_a_missing_or_null_committer_is_none_rather_than_a_uid() -> None:
    assert catalog._committer({"committer": "alice"}) == "alice"
    assert catalog._committer({"committer": None}) is None
    assert catalog._committer({"committer": ""}) is None
    assert catalog._committer({}) is None
