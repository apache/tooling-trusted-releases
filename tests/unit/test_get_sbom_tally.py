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

import atr.get.sbom as sbom
import atr.sbom.models as models


def test_license_tally_counts_new_and_changed_within_each_category() -> None:
    old = [_issue("stable", "MIT", models.licenses.Category.B)]
    items = [
        _issue("fresh", "GPL-3.0-only", models.licenses.Category.X),
        _issue("stable", "Apache-2.0", models.licenses.Category.B),
    ]

    tally = {row[0]: row for row in sbom._license_tally(items, old)}

    # Category, count, new, changed
    assert tally["Category X"][:4] == ("Category X", 1, 1, 0)
    assert tally["Category B"][:4] == ("Category B", 1, 0, 1)


def test_license_tally_keeps_the_declared_license_string_as_written() -> None:
    items = [_issue("fresh", "EPLv2", models.licenses.Category.X, any_unknown=True)]

    (row,) = sbom._license_tally(items, None)

    assert row[0] == "Category X (unrecognised license)"
    assert row[4] == ["Component fresh@1.0 declares license EPLv2"]


def test_license_tally_omits_comparison_counts_without_a_previous_release() -> None:
    items = [_issue("fresh", "GPL-3.0-only", models.licenses.Category.X)]

    (row,) = sbom._license_tally(items, None)

    assert row[2] is None
    assert row[3] is None


def test_license_tally_groups_optional_category_x_on_its_own_with_a_reminder() -> None:
    items = [
        _issue("optional", "GPL-3.0-only", models.licenses.Category.X, scope="optional"),
        _issue("required", "GPL-3.0-only", models.licenses.Category.X),
        _issue("weak", "EPL-2.0", models.licenses.Category.B, scope="optional"),
    ]

    tally = {row[0]: row for row in sbom._license_tally(items, None)}

    assert sorted(tally) == ["Category B", "Category X", "Optional dependency with category X license"]
    optional = tally["Optional dependency with category X license"]
    assert optional[4] == ["Component optional@1.0 declares license GPL-3.0-only"]
    assert optional[5] == "Make sure including the following dependencies is intentional."
    assert tally["Category X"][5] is None


def _issue(
    name: str,
    expression: str,
    category: models.licenses.Category,
    any_unknown: bool = False,
    scope: str | None = None,
) -> models.licenses.Issue:
    return models.licenses.Issue(
        component_name=name,
        component_version="1.0",
        license_expression=expression,
        category=category,
        any_unknown=any_unknown,
        scope=scope,
    )
