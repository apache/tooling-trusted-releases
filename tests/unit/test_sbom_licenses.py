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

import cyclonedx.model.license as cdx_license
import pytest

import atr.sbom.constants as constants
import atr.sbom.licenses as licenses
import atr.sbom.models as models
import tests.unit.sboms as sboms


def test_expression() -> None:
    assert licenses.expression(cdx_license.LicenseExpression(value="Apache-2.0 OR MIT")) == "Apache-2.0 OR MIT"
    assert licenses.expression(cdx_license.DisjunctiveLicense(id="Apache-2.0")) == "Apache-2.0"
    # A licence with no SPDX identifier still carries a name of its own
    assert licenses.expression(cdx_license.DisjunctiveLicense(name="Some bespoke licence")) == "Some bespoke licence"


def test_assess_chooses_within_a_disjunction_whose_operand_carries_an_exception() -> None:
    reading = licenses.assess("MIT OR GPL-2.0-only WITH Classpath-exception-2.0", is_expression=True)

    assert (reading.category, reading.chosen) == (models.licenses.Category.A, "MIT")


def test_assess_picks_the_friendliest_half_of_a_disjunction_and_sets_the_rest_aside() -> None:
    reading = licenses.assess("Apache-2.0 OR GPL-3.0-only", is_expression=True)

    assert (reading.category, reading.chosen) == (models.licenses.Category.A, "Apache-2.0")
    # The half not taken is kept so the report can show what else was on offer
    assert reading.alternatives == [("GPL-3.0-only", models.licenses.Category.X)]


def test_assess_offers_no_choice_for_a_single_licence_or_a_conjunction() -> None:
    single = licenses.assess("Apache-2.0", is_expression=False)
    conjunction = licenses.assess("Apache-2.0 AND GPL-3.0-only", is_expression=True)

    # A single licence, or an AND that all applies, carries the whole expression with no half to pick
    assert (single.chosen, single.alternatives) == (None, [])
    assert (conjunction.chosen, conjunction.category) == (None, models.licenses.Category.X)


def test_assess_offers_no_choice_where_a_conjunction_sits_inside_a_disjunction() -> None:
    nested = licenses.assess("Apache-2.0 OR (MIT AND GPL-3.0-only)", is_expression=True)
    leading = licenses.assess("(Apache-2.0 AND MIT) OR GPL-3.0-only", is_expression=True)

    assert (nested.chosen, nested.category) == (None, models.licenses.Category.X)
    assert (leading.chosen, leading.category) == (None, models.licenses.Category.X)


def test_assess_unwraps_outer_parentheses_around_a_disjunction() -> None:
    maven = licenses.assess("(CDDL-1.0 OR GPL-2.0-with-classpath-exception)", is_expression=True)
    doubled = licenses.assess("((MIT OR GPL-3.0-only))", is_expression=True)

    assert (maven.category, maven.chosen) == (models.licenses.Category.B, "CDDL-1.0")
    assert maven.alternatives == [("GPL-2.0-with-classpath-exception", models.licenses.Category.X)]
    assert (doubled.category, doubled.chosen) == (models.licenses.Category.A, "MIT")


def test_check() -> None:
    good, warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "permissive", "licenses": [{"license": {"id": "Apache-2.0"}}]},
            {"type": "library", "name": "forbidden", "licenses": [{"license": {"id": "GPL-3.0-only"}}]},
            {"type": "library", "name": "named", "licenses": [{"license": {"name": "Some bespoke licence"}}]},
            {"type": "library", "name": "unlicensed"},
        ),
        include_all=True,
    )

    assert [(issue.component_name, issue.category) for issue in good] == [
        ("permissive", models.licenses.Category.A),
    ]
    assert warnings == []
    # A licence ATR cannot place is worth a look, so it may not pass by unremarked
    assert sorted((issue.component_name, issue.category, issue.any_unknown) for issue in errors) == [
        ("forbidden", models.licenses.Category.X, False),
        ("named", models.licenses.Category.X, True),
    ]


def test_check_categorises_a_licence_named_in_full() -> None:
    # Components that give no SPDX identifier name their licence however their build file spelled
    # it, so the category must not depend on that spelling
    good, warnings, errors = licenses.check(
        sboms.with_components(
            {
                "type": "library",
                "name": "maven-style",
                "licenses": [{"license": {"name": "Apache License, Version 2.0"}}],
            },
            {"type": "library", "name": "spdx-style", "licenses": [{"license": {"name": "Apache License 2.0"}}]},
            {"type": "library", "name": "definite", "licenses": [{"license": {"name": "The MIT License"}}]},
            {
                "type": "library",
                "name": "abbreviated",
                "licenses": [{"license": {"name": "Eclipse Public License v2.0"}}],
            },
        ),
        include_all=True,
    )

    assert sorted(issue.component_name for issue in good) == ["definite", "maven-style", "spdx-style"]
    assert [issue.component_name for issue in warnings] == ["abbreviated"]
    assert [issue.category for issue in warnings] == [models.licenses.Category.B]
    assert errors == []


def test_check_categorises_a_public_domain_declaration_as_category_a() -> None:
    # ASF policy lets us include works in the public domain, and components declaring one tend to
    # name it rather than reach for an SPDX identifier
    good, warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "named", "licenses": [{"license": {"name": "Public Domain"}}]},
            {"type": "library", "name": "hyphenated", "licenses": [{"license": {"name": "public-domain"}}]},
            {"type": "library", "name": "definite", "licenses": [{"license": {"name": "The Public Domain"}}]},
            {"type": "library", "name": "dedicated", "licenses": [{"license": {"id": "CC0-1.0"}}]},
        ),
        include_all=True,
    )

    assert sorted(issue.component_name for issue in good) == ["dedicated", "definite", "hyphenated", "named"]
    assert warnings == []
    assert errors == []


def test_check_categorises_an_aliased_spelling() -> None:
    _good, warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "compact", "licenses": [{"license": {"name": "EPLv2"}}]},
            {"type": "library", "name": "deprecated", "licenses": [{"expression": "GPL-2.0-with-classpath-exception"}]},
        ),
    )

    assert [(issue.component_name, issue.category, issue.any_unknown) for issue in warnings] == [
        ("compact", models.licenses.Category.B, False),
    ]
    assert [(issue.component_name, issue.category, issue.any_unknown) for issue in errors] == [
        ("deprecated", models.licenses.Category.X, False),
    ]


def test_check_categorises_the_unicode_licence_v3_as_category_a() -> None:
    # LEGAL-660 found Unicode License v3 to be Category A, like the Unicode licence before it
    good, warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "identified", "licenses": [{"license": {"id": "Unicode-3.0"}}]},
            {"type": "library", "name": "named", "licenses": [{"license": {"name": "Unicode License v3"}}]},
        ),
        include_all=True,
    )

    assert sorted((issue.component_name, issue.category) for issue in good) == [
        ("identified", models.licenses.Category.A),
        ("named", models.licenses.Category.A),
    ]
    assert warnings == []
    assert errors == []


def test_check_a_disjunction_settles_on_the_friendliest_category() -> None:
    # A component offered under "A OR B" may be taken under whichever half is easier to live with
    good, warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "dual", "licenses": [{"expression": "Apache-2.0 OR GPL-3.0-only"}]},
        ),
        include_all=True,
    )

    assert [issue.component_name for issue in good] == ["dual"]
    assert warnings == []
    assert errors == []


@pytest.mark.parametrize("subject", [False, True])
@pytest.mark.parametrize("source", [False, True])
def test_check_includes_nested_components(subject, source) -> None:
    parent = {
        "type": "library",
        "name": "unlicensed-parent",
        "components": [
            {"type": "library", "name": "forbidden", "licenses": [{"license": {"id": "GPL-3.0-only"}}]},
            {
                "type": "library",
                "name": "weak-copyleft",
                "licenses": [{"license": {"id": "EPL-2.0"}}],
                "components": [
                    {"type": "library", "name": "permissive", "licenses": [{"license": {"id": "MIT"}}]},
                ],
            },
        ],
    }
    bom = sboms.build({"metadata": {"component": parent}} if subject else {"components": [parent]})
    good, warnings, errors = licenses.check(bom, include_all=True, is_source_release=source)

    assert [issue.component_name for issue in good] == ["permissive"]
    assert [issue.component_name for issue in warnings] == ([] if source else ["weak-copyleft"])
    assert sorted(issue.component_name for issue in errors) == (
        ["forbidden", "weak-copyleft"] if source else ["forbidden"]
    )


def test_check_records_the_chosen_half_of_a_disjunction_it_still_flags() -> None:
    # "B OR X" still warns, but only on the friendlier B half, and the report keeps the half it settled on
    _good, warnings, _errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "weak-or-forbidden", "licenses": [{"expression": "EPL-2.0 OR GPL-3.0-only"}]},
        ),
    )

    assert [(issue.category, issue.chosen, issue.license_expression) for issue in warnings] == [
        (models.licenses.Category.B, "EPL-2.0", "EPL-2.0 OR GPL-3.0-only"),
    ]


def test_check_a_conjunction_settles_on_the_sternest_category() -> None:
    # "A AND B" binds the component to both, so the sterner half decides
    _good, _warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "both", "licenses": [{"expression": "Apache-2.0 AND GPL-3.0-only"}]},
        ),
    )

    assert [(issue.component_name, issue.category) for issue in errors] == [("both", models.licenses.Category.X)]


def test_check_category_b_is_an_error_in_a_source_release() -> None:
    # Category B may ship in a binary but not in source, so a source release turns the warning into an error
    _good, warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "weak-copyleft", "licenses": [{"license": {"id": "EPL-2.0"}}]},
        ),
        is_source_release=True,
    )

    assert warnings == []
    assert [(issue.component_name, issue.category) for issue in errors] == [
        ("weak-copyleft", models.licenses.Category.B),
    ]


def test_check_optional_category_x_is_a_warning_and_excluded_is_left_out() -> None:
    # An excluded dependency isn't part of the release at all
    gpl = [{"license": {"id": "GPL-3.0-only"}}]
    _good, warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "optional", "scope": "optional", "licenses": gpl},
            {"type": "library", "name": "required", "scope": "required", "licenses": gpl},
            {"type": "library", "name": "excluded", "scope": "excluded", "licenses": gpl},
            {
                "type": "library",
                "name": "excluded-b",
                "scope": "excluded",
                "licenses": [{"license": {"id": "EPL-2.0"}}],
            },
        ),
        is_source_release=True,
    )

    assert [(issue.component_name, issue.scope) for issue in warnings] == [("optional", "optional")]
    assert [issue.component_name for issue in errors] == ["required"]


def test_check_judges_a_package_by_its_most_binding_scope() -> None:
    # A package that is required anywhere ships, whatever its licensed appearance says
    gpl = [{"license": {"id": "GPL-3.0-only"}}]
    _good, warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "twice", "version": "1", "scope": "excluded", "licenses": gpl},
            {"type": "library", "name": "twice", "version": "1"},
            {"type": "library", "name": "both", "version": "1", "scope": "optional", "licenses": gpl},
            {"type": "library", "name": "both", "version": "1", "scope": "excluded"},
        ),
    )

    assert [(issue.component_name, issue.scope) for issue in errors] == [("twice", "required")]
    assert [(issue.component_name, issue.scope) for issue in warnings] == [("both", "optional")]


def test_check_keeps_components_with_no_identity_apart() -> None:
    # Nothing says two unnamed components are the same package, so a required one doesn't make
    # an optional one ship. The CycloneDX library wants a name, so these have an empty one
    gpl = [{"license": {"id": "GPL-3.0-only"}}]
    _good, warnings, errors = licenses.check(
        sboms.with_components(
            {"type": "library", "name": "", "scope": "required"},
            {"type": "library", "name": "", "scope": "optional", "licenses": gpl},
        ),
    )

    assert [issue.scope for issue in warnings] == ["optional"]
    assert errors == []


def test_check_matches_a_package_named_only_by_its_purl() -> None:
    # The purl fills in the missing name and version, so both appearances are one package
    gpl = [{"license": {"id": "GPL-3.0-only"}}]
    _good, warnings, errors = licenses.check(
        sboms.with_components(
            {
                "type": "library",
                "name": "",
                "purl": "pkg:maven/org.example/lib@1.0",
                "scope": "optional",
                "licenses": gpl,
            },
            {"type": "library", "purl": "pkg:maven/org.example/lib@1.0", "name": "lib", "version": "1.0"},
        ),
    )

    assert warnings == []
    assert [(issue.component_name, issue.scope) for issue in errors] == [("unknown", "required")]


def test_check_reports_the_licence_as_the_component_declared_it() -> None:
    good, _warnings, _errors = licenses.check(
        sboms.with_components(
            {
                "type": "library",
                "name": "maven-style",
                "licenses": [{"license": {"name": "Apache License, Version 2.0"}}],
            },
        ),
        include_all=True,
    )

    assert [issue.license_expression for issue in good] == ["Apache License, Version 2.0"]


def test_license_names_resolve_to_exactly_one_identifier() -> None:
    names = [licenses._normalised_name(name) for name in constants.licenses.LICENSE_NAMES.values()]

    assert len(names) == len(set(names))
