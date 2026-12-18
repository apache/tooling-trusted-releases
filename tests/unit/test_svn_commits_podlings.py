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
from typing import Any

import pytest

import atr.svn.commits as commits


def _payload(changed: Any, pubsub_path: str = "/svn/asf/commit") -> dict[str, Any]:
    return {
        "pubsub_topics": ["commit", "svn"],
        "pubsub_path": pubsub_path,
        "commit": {"id": 1930001, "committer": "jmclean", "changed": changed},
    }


@pytest.mark.asyncio
async def test_handle_queues_metadata_update_for_podlings_commit() -> None:
    payload = _payload({"incubator/public/trunk/content/podlings.xml": {"flags": "U  "}})
    with (
        mock.patch.object(commits.tasks, "metadata_update", new=mock.AsyncMock()) as queued,
        mock.patch.object(commits.catalog, "catalogue_commit", new=mock.AsyncMock()) as catalogued,
    ):
        assert await commits.handle(payload) is None
    queued.assert_awaited_once()
    catalogued.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_ignores_other_asf_commits() -> None:
    payload = _payload({"incubator/public/trunk/content/podlings.dtd": {"flags": "U  "}})
    with mock.patch.object(commits.tasks, "metadata_update", new=mock.AsyncMock()) as queued:
        assert await commits.handle(payload) is None
    queued.assert_not_awaited()


def test_touches_podlings_alongside_other_paths() -> None:
    changed = {
        "incubator/public/trunk/content/projects/amoro.xml": {"flags": "U  "},
        "incubator/public/trunk/content/podlings.xml": {"flags": "U  "},
    }
    assert commits._touches_podlings(_payload(changed)) is True


def test_touches_podlings_not_for_dist_incubator_paths() -> None:
    changed = {"release/incubator/amoro/0.8.0/apache-amoro-0.8.0-src.tar.gz": {"flags": "A  "}}
    assert commits._touches_podlings(_payload(changed, "/svn/dist/release/commit")) is False


@pytest.mark.parametrize("payload", [{}, {"commit": "r1"}, {"commit": {"changed": ["podlings.xml"]}}])
def test_touches_podlings_tolerates_malformed_payloads(payload: dict[str, Any]) -> None:
    assert commits._touches_podlings(payload) is False
