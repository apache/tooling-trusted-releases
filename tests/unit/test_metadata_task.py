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

import aiohttp
import pytest

import atr.constants as constants
import atr.datasources.apache as apache
import atr.models.sql as sql
import atr.tasks as tasks
import atr.tasks.metadata as metadata


@pytest.mark.asyncio
async def test_update_schedules_the_next_run_even_when_a_fetch_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule_next = mock.AsyncMock()
    monkeypatch.setattr(tasks, "schedule_next", schedule_next)
    monkeypatch.setattr(apache, "update_metadata", mock.AsyncMock(side_effect=aiohttp.ClientError("svn is down")))
    handler = tasks.resolve(sql.TaskType.METADATA_UPDATE)

    with pytest.raises(metadata.UpdateError, match="svn is down"):
        await handler({"asf_uid": constants.SYSTEM_SERVICE_UID, "next_schedule_seconds": 86400})

    schedule_next.assert_awaited_once_with(constants.SYSTEM_SERVICE_UID, 86400, tasks.metadata_update)
