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

from typing import Final

import pytest

import atr.models.safe as safe
import atr.shared.distribution as distribution
import atr.storage.outcome as outcome

_METADATA: Final = (
    "<metadata><versioning><lastUpdated>20261215184816</lastUpdated>"
    "<versions><version>7</version></versions></versioning></metadata>"
)


class FakeResponse:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def raise_for_status(self):
        return None

    async def text(self):
        return _METADATA


class FakeSession:
    def __init__(self):
        self.headers = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    def get(self, _url, headers=None):
        self.headers.append(headers)
        return FakeResponse()


@pytest.mark.parametrize(
    ("url", "identified"),
    [
        ("https://repo1.maven.org/maven2/org/apache/maven/maven/maven-metadata.xml", True),
        ("https://repository.apache.org/content/groups/staging/org/apache/maven/maven/maven-metadata.xml", False),
    ],
)
async def test_only_maven_central_gets_the_atr_user_agent(
    monkeypatch: pytest.MonkeyPatch, url: str, identified: bool
) -> None:
    session = FakeSession()
    monkeypatch.setattr(distribution.util, "create_secure_session", lambda **_kwargs: session)

    result = await distribution.json_from_maven_xml(url, safe.VersionKey("7"))

    assert isinstance(result, outcome.Result)
    agent = (session.headers[0] or {}).get("User-Agent", "")
    assert ("mailto:dev@tooling.apache.org" in agent) is identified
