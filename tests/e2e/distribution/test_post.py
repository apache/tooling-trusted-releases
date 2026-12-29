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

import json
import os
from typing import Any, Final

import e2e.distribution.conftest as conftest
import e2e.helpers as helpers
from playwright.sync_api import APIResponse, Page, expect

_BASE_URL: Final[str] = os.environ.get("ATR_BASE_URL", "https://localhost.apache.org:8080")
_SHA256: Final[str] = "sha256:" + ("ab" * 32)
_SHA512: Final[str] = "sha512:" + ("cd" * 64)


def test_stage_records_an_npm_package_without_looking_for_it(page_draft: Page) -> None:
    jwt = _jwt(page_draft)

    first = _stage(page_draft, jwt, "e2e-declared", None)
    assert first.ok, first.text()
    # A workflow run again sends the same package, now with its checksum
    second = _stage(page_draft, jwt, "e2e-declared", _SHA512)
    assert second.ok, second.text()

    listed = helpers.api_get(
        page_draft.request, f"/api/distribution/list/{conftest.PROJECT_KEY}/{conftest.VERSION_KEY}"
    )
    entries = [entry for entry in listed["distributions"] if entry["package"] == "e2e-declared"]
    assert len(entries) == 1
    entry = entries[0]
    assert (entry["platform"], entry["staging"], entry["pending"]) == ("NPM", True, True)
    assert (entry["checksum"], entry["upload_date"]) == (_SHA512, None)

    helpers.visit(page_draft, conftest.LIST_URL)
    row = page_draft.locator("tr").filter(has_text="e2e-declared")
    expect(row).to_contain_text("Release only")


def test_stage_refuses_a_checksum_npm_does_not_publish(page_draft: Page) -> None:
    response = _stage(page_draft, _jwt(page_draft), "e2e-refused", _SHA256)

    assert response.status == 400
    listed = helpers.api_get(
        page_draft.request, f"/api/distribution/list/{conftest.PROJECT_KEY}/{conftest.VERSION_KEY}"
    )
    assert [entry for entry in listed["distributions"] if entry["package"] == "e2e-refused"] == []


def test_stage_repository_needs_an_address(page_draft: Page) -> None:
    helpers.visit(page_draft, conftest.REPOSITORY_URL)
    page_draft.get_by_role("button", name="Find packages").click()

    expect(page_draft.get_by_text("Enter the address of a staging repository")).to_be_visible()
    expect(page_draft.get_by_role("button", name="Find packages")).to_be_visible()


def _jwt(page: Page) -> str:
    pat = page.request.get(f"{_BASE_URL}/test/pat").text().strip()
    created = _post(page, "/api/jwt/create", {"asfuid": "test", "pat": pat})
    return created.json()["jwt"]


def _post(page: Page, path: str, data: dict[str, Any], jwt: str | None = None) -> APIResponse:
    headers = {"Content-Type": "application/json"}
    if jwt is not None:
        headers["Authorization"] = f"Bearer {jwt}"
    return page.request.post(f"{_BASE_URL}{path}", headers=headers, data=json.dumps(data))


def _stage(page: Page, jwt: str, package: str, checksum: str | None) -> APIResponse:
    data = {
        "project": conftest.PROJECT_KEY,
        "version": conftest.VERSION_KEY,
        "platform": "NPM",
        "distribution_package": package,
        "distribution_version": conftest.VERSION_KEY,
        "distribution_checksum": checksum,
        "details": False,
    }
    return _post(page, "/api/distribution/stage", data, jwt)
