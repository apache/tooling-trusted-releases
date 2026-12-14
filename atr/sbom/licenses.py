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

import re
from typing import TYPE_CHECKING, Final

from cyclonedx.model.license import DisjunctiveLicense, License, LicenseExpression

if TYPE_CHECKING:
    from cyclonedx.model.bom import Bom
    from cyclonedx.model.component import Component
    from packageurl import PackageURL

from . import constants, models
from .spdx import license_expression_atoms

# Words that carry no distinguishing meaning, so that "Apache License, Version 2.0" and the SPDX
# name "Apache License 2.0" reduce to the same thing
_NAME_NOISE: Final[frozenset[str]] = frozenset({"the", "license", "licence", "licenses", "licences", "version", "v"})
_NAME_SPLIT: Final[re.Pattern[str]] = re.compile(r"[^0-9a-z]+")
_NAME_VERSION: Final[re.Pattern[str]] = re.compile(r"^v(\d.*)$")
UNNAMED_COMPONENT: Final[str] = "Unnamed component"

# How sternly ATR views each category, so that min() finds the friendliest of a set and max() the sternest
_CATEGORY_SEVERITY: Final[dict[models.licenses.Category, int]] = {
    models.licenses.Category.A: 0,
    models.licenses.Category.B: 1,
    models.licenses.Category.X: 2,
}


def binding_scope(scopes: set[str]) -> str:
    # The scope that stands for a package seen with each of scopes. Any required appearance means
    # it ships, so required wins, then optional
    for scope in ("required", "optional", "excluded"):
        if scope in scopes:
            return scope
    return "required"


def check(
    bom_value: Bom,
    include_all: bool = False,
    is_source_release: bool = False,
) -> tuple[list[models.licenses.Issue], list[models.licenses.Issue], list[models.licenses.Issue]]:
    warnings: list[models.licenses.Issue] = []
    errors: list[models.licenses.Issue] = []
    good: list[models.licenses.Issue] = []

    components: list[Component] = list(bom_value.components)
    if bom_value.metadata and bom_value.metadata.component:
        components = [bom_value.metadata.component, *components]
    for component in components:
        components.extend(component.components)
    scopes = _merged_scopes(components)

    for component in components:
        name = component.name or "unknown"
        version = component.version
        key = package_key(component.purl, component.name, component.version)
        scope = scopes[key] if (key is not None) else _own_scope(component)
        type = component.type

        if not component.licenses:
            continue

        for license_choice in component.licenses:
            license_expr = expression(license_choice)
            if not license_expr:
                continue

            reading = assess(license_expr, isinstance(license_choice, LicenseExpression))
            issue = models.licenses.Issue(
                component_name=name,
                component_version=version,
                license_expression=license_expr,
                category=reading.category,
                any_unknown=reading.any_unknown,
                chosen=reading.chosen,
                scope=scope,
                component_type=type,
            )
            if reading.category == models.licenses.Category.A:
                if include_all:
                    good.append(issue)
            elif scope == "excluded":
                # An excluded component isn't part of the release, so its licence isn't a warning or an
                # error. The review check still records a Category X one as a note
                continue
            elif reading.category == models.licenses.Category.B:
                # Category B may ship in a binary but not in source, so a source release makes it an error
                (errors if is_source_release else warnings).append(issue)
            elif scope == "optional":
                # An optional dependency may be left out of what the release ships, which the
                # release manager has to make sure of
                warnings.append(issue)
            else:
                errors.append(issue)

    return good, warnings, errors


def assess(license_expr: str, is_expression: bool) -> models.licenses.Choice:
    # Read one declared licence. "A OR B" lets the component be used under either half, so the
    # friendliest half decides and the rest are set aside as alternatives. Anything else - an AND,
    # parentheses, or a licence standing on its own - all applies at once, so there the sternest
    # half wins and there is no choice to offer
    disjunction = False
    if is_expression:
        try:
            atoms, disjunction = license_expression_atoms(license_expr)
        except ValueError:
            atoms = {license_expr}
    else:
        atoms = {license_expr}

    ordered = sorted(atoms)
    categories = {atom: _atom_category(atom) for atom in ordered}

    if disjunction:
        chosen = min(ordered, key=lambda atom: _category_severity(categories[atom]))
        return models.licenses.Choice(
            expression=license_expr,
            category=_resolved_category(categories[chosen]),
            any_unknown=(categories[chosen] is None),
            chosen=chosen,
            alternatives=[(atom, _resolved_category(categories[atom])) for atom in ordered if atom != chosen],
        )

    worst = max(categories.values(), key=_category_severity)
    return models.licenses.Choice(
        expression=license_expr,
        category=_resolved_category(worst),
        any_unknown=(worst is None),
    )


def expression(license_choice: License) -> str | None:
    # A licence is either an SPDX expression or a single licence, and a single licence carries a
    # name of its own where it has no SPDX identifier to give
    if isinstance(license_choice, LicenseExpression):
        return license_choice.value
    if isinstance(license_choice, DisjunctiveLicense):
        return license_choice.id or license_choice.name
    return None


def package_key(
    purl: PackageURL | None, name: str | None, version: str | None
) -> tuple[str | None, str, str | None] | None:
    # The package a component is, so that its appearances meet. A purl fills in a missing name or
    # version. A component with no purl, name or version can't be told apart from another like it,
    # so it gets None and stands on its own
    name = name or (purl.name if purl else None)
    version = version or (purl.version if purl else None)
    if (purl is None) and (name is None) and (version is None):
        return None
    return (str(purl) if purl else None), (name or UNNAMED_COMPONENT), version


def _atom_category(atom: str) -> models.licenses.Category | None:
    # None where ATR does not recognise the licence at all, which the caller treats as sternly as X
    folded = _folded_atom(atom)
    if folded in constants.licenses.CATEGORY_A_LICENSES_FOLD:
        return models.licenses.Category.A
    if folded in constants.licenses.CATEGORY_B_LICENSES_FOLD:
        return models.licenses.Category.B
    if folded in constants.licenses.CATEGORY_X_LICENSES_FOLD:
        return models.licenses.Category.X
    return None


def _category_severity(category: models.licenses.Category | None) -> int:
    # A is the easiest to live with and an unrecognised licence the sternest, so min() picks the
    # friendliest category of a set and max() the sternest
    return 3 if (category is None) else _CATEGORY_SEVERITY[category]


def _folded_atom(atom: str) -> str:
    resolved = _NAME_TO_ID.get(_normalised_name(atom))
    return (resolved if (resolved is not None) else atom).casefold()


def _merged_scopes(components: list[Component]) -> dict[tuple[str | None, str, str | None], str]:
    seen: dict[tuple[str | None, str, str | None], set[str]] = {}
    for component in components:
        key = package_key(component.purl, component.name, component.version)
        if key is not None:
            seen.setdefault(key, set()).add(_own_scope(component))
    return {key: binding_scope(scopes) for key, scopes in seen.items()}


def _name_to_id() -> dict[str, str]:
    index: dict[str, str] = {}
    for license_id, name in constants.licenses.LICENSE_NAMES.items():
        index[_normalised_name(name)] = license_id
    for alias, license_id in constants.licenses.LICENSE_ALIASES.items():
        index[_normalised_name(alias)] = license_id
    for license_ids in constants.licenses.LICENSES.values():
        for license_id in license_ids:
            index.setdefault(_normalised_name(license_id), license_id)
    return index


def _own_scope(component: Component) -> str:
    # A missing scope is required, as CycloneDX reads it
    return component.scope.value if (component.scope is not None) else "required"


def _resolved_category(category: models.licenses.Category | None) -> models.licenses.Category:
    # A licence ATR cannot place reads as None, and that is as concerning as Category X, so X stands
    # in for the unknown
    return category if (category is not None) else models.licenses.Category.X


def _normalised_name(text: str) -> str:
    words = []
    for word in _NAME_SPLIT.split(text.casefold()):
        if (not word) or (word in _NAME_NOISE):
            continue
        version = _NAME_VERSION.match(word)
        words.append(version.group(1) if version else word)
    return " ".join(words)


_NAME_TO_ID: Final[dict[str, str]] = _name_to_id()
