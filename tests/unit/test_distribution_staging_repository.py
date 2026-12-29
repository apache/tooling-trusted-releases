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

import htpy
import pytest

import atr.get.distribution as distribution
import atr.models.distribution
import atr.models.safe as safe

_PROJECT = safe.ProjectKey("example")
_URLS = [f"https://repository.apache.org/content/repositories/example-{number}" for number in (1, 2)]
_VERSION = safe.VersionKey("1.0.0")


async def test_found_packages_are_recorded_from_a_button_above_them(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(distribution, "_list_distributions", mock.AsyncMock(return_value=[]))
    monkeypatch.setattr("atr.db.interaction.release_distribution_checks_held", mock.AsyncMock(return_value=False))
    monkeypatch.setattr("atr.form.csrf_input", lambda: htpy.input(type="hidden", name="csrf_token"))
    monkeypatch.setattr("atr.shared.distribution.release_validated", mock.AsyncMock())
    monkeypatch.setattr("atr.template.blank", mock.AsyncMock(side_effect=lambda _title, content: str(content)))
    monkeypatch.setattr("atr.util.as_url", lambda route, **_kwargs: f"/{route.__name__}")
    found = [atr.models.distribution.StagedRepository(url, final=True, packages=[], unrecordable=[]) for url in _URLS]

    page = await distribution.stage_repository_page(_PROJECT, _VERSION, found)

    assert "<textarea" not in page
    assert f'value="{"\n".join(_URLS)}"' in page
    assert page.index("Record these packages") < page.index("<h2")
    assert 'href="/stage_repository"' in page
