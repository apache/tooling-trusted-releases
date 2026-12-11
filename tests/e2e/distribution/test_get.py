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

from playwright.sync_api import Page, expect


def test_record_form_clears_a_field_it_hides(page_record: Page) -> None:
    platform = page_record.locator("select[name='platform']")
    platform.select_option("Artifact Hub")
    page_record.locator("#owner_namespace").fill("example")
    page_record.locator("#checksum").fill("sha256:" + ("ab" * 32))

    # PyPI has no namespace, and ATR compares no checksum there
    platform.select_option("PyPI")

    expect(page_record.locator("#owner_namespace")).to_have_value("")
    expect(page_record.locator("#checksum")).to_have_value("")


def test_record_form_names_fields_as_the_platform_does(page_record: Page) -> None:
    platform = page_record.locator("select[name='platform']")
    namespace_label = page_record.locator("label[for='owner_namespace']")
    package_label = page_record.locator("label[for='package']")

    platform.select_option("Maven Central")
    expect(namespace_label).to_contain_text("groupId")
    expect(package_label).to_contain_text("artifactId")
    # The marker for a required field is kept beside the new name
    expect(package_label).to_contain_text("*")

    platform.select_option("Artifact Hub")
    expect(namespace_label).to_contain_text("Repository")
    expect(package_label).to_contain_text("Chart")


def test_record_form_shows_only_the_fields_of_the_platform(page_record: Page) -> None:
    platform = page_record.locator("select[name='platform']")
    namespace = page_record.locator("#owner_namespace")
    checksum = page_record.locator("#checksum")

    platform.select_option("Maven Central")
    expect(namespace).to_be_visible()
    expect(checksum).to_be_hidden()

    platform.select_option("PyPI")
    expect(namespace).to_be_hidden()
    expect(checksum).to_be_hidden()

    platform.select_option("Artifact Hub")
    expect(namespace).to_be_visible()
    expect(checksum).to_be_visible()
