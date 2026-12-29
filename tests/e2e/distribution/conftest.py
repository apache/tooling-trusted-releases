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
from __future__ import annotations

from typing import TYPE_CHECKING, Final

import e2e.helpers as helpers
import pytest

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import Browser, BrowserContext, Page

PROJECT_KEY: Final[str] = "test"
VERSION_KEY: Final[str] = "0.1+e2e-distribution"
LIST_URL: Final[str] = f"/distribution/list/{PROJECT_KEY}/{VERSION_KEY}"
RECORD_URL: Final[str] = f"/distribution/stage/record/{PROJECT_KEY}/{VERSION_KEY}"
REPOSITORY_URL: Final[str] = f"/distribution/stage/repository/{PROJECT_KEY}/{VERSION_KEY}"


@pytest.fixture(scope="module")
def draft_context(browser: Browser) -> Generator[BrowserContext]:
    """Create a release in the compose phase, which needs no files to record a distribution."""
    context = browser.new_context(ignore_https_errors=True)
    page = context.new_page()

    helpers.log_in(page)

    helpers.delete_release_if_exists(page, PROJECT_KEY, VERSION_KEY)

    helpers.visit(page, f"/start/{PROJECT_KEY}")
    page.locator("input#version_key").fill(VERSION_KEY)
    page.get_by_role("button", name="Start new release").click()
    page.wait_for_url(f"**/compose/{PROJECT_KEY}/{VERSION_KEY}")

    page.close()

    yield context

    context.close()


@pytest.fixture
def page_draft(draft_context: BrowserContext) -> Generator[Page]:
    page = draft_context.new_page()
    yield page
    page.close()


@pytest.fixture
def page_record(page_draft: Page) -> Page:
    """The form that records a staged distribution of the draft."""
    helpers.visit(page_draft, RECORD_URL)
    return page_draft
