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

"""
Load the dist watcher's tunables from the distrule table into a DistRules snapshot.

Kept out of svn/dist.py so the decomposer stays a pure module with no database imports.
The app and KEYS backfill load through load(); callers reading raw sqlite rows can build
the same snapshot from snapshot(), so the row-to-rules mapping lives in one place.
changes() checks a change to the rules against every dist path ATR knows before it is made.
"""

import asyncio
import collections.abc as abc
from typing import NamedTuple

import sqlalchemy

import atr.db as db
import atr.models.sql as sql
import atr.svn.dist as dist


class Change(NamedTuple):
    # A dist path the watcher would read differently under other rules. None is a path it doesn't
    # read as part of a release at all
    path: str
    before: Reading | None
    after: Reading | None


class Reading(NamedTuple):
    # How the dist watcher reads one dist path: the area it sits in, the name and version it finds,
    # and the project a remap sends that name to where one does
    area: str
    decomposed: dist.Decomposed
    target: str | None


class Row(NamedTuple):
    # One distrule row reduced to the columns the snapshot reads, so an ORM row and a raw
    # sqlite tuple reach snapshot() the same way. kind matches a DistRuleKind by value
    kind: str
    committee: str | None
    subproject: str | None
    pattern: str | None
    target: str | None


def as_row(rule: sql.DistRule) -> Row:
    return Row(str(rule.kind), rule.committee, rule.subproject, rule.pattern, rule.target)


async def changes(data: db.Session, after: abc.Iterable[Row]) -> list[Change]:
    # The dist paths ATR knows that the rules in after would read differently from the rules in
    # force: every catalogued artifact, archived ones too, and every file of a release waiting to
    # be filed. Reading them all takes seconds, so it's done off the event loop
    paths = await _known_paths(data)
    before = await load(data)
    return await asyncio.to_thread(_changes, before, snapshot(after), paths)


def empty() -> dist.DistRules:
    # A snapshot with no rules loaded. The decomposer still finds versions structurally; it just
    # knows no buckets or remaps. Useful as a non-optional default a caller overwrites once it has
    # a database to load from
    return dist.DistRules(
        project_remaps={},
        grouping_buckets=frozenset(),
        committee_buckets=frozenset(),
        excluded_parts=frozenset(),
        name_build_suffixes=frozenset(),
        airflow_provider_areas=frozenset(),
    )


async def load(data: db.Session) -> dist.DistRules:
    # Only enabled rows join the snapshot; a disabled row stays in the table with its note
    rows = await data.dist_rule(enabled=True).all()
    return snapshot(as_row(rule) for rule in rows)


def snapshot(rows: abc.Iterable[Row]) -> dist.DistRules:
    # Group the rows by kind once, then read each collection off its kind's rows. A row missing the
    # column its kind needs is skipped in the helper rather than trusted, so a half-filled row can't
    # corrupt the snapshot
    by_kind: dict[str, list[Row]] = {}
    for row in rows:
        by_kind.setdefault(str(row.kind), []).append(row)

    return dist.DistRules(
        project_remaps=_remaps(by_kind.get(str(sql.DistRuleKind.PROJECT_REMAP), [])),
        grouping_buckets=_patterns(by_kind.get(str(sql.DistRuleKind.GROUPING_BUCKET), [])),
        committee_buckets=_committee_patterns(by_kind.get(str(sql.DistRuleKind.COMMITTEE_BUCKET), [])),
        excluded_parts=_patterns(by_kind.get(str(sql.DistRuleKind.EXCLUDED_PART), [])),
        name_build_suffixes=_patterns(by_kind.get(str(sql.DistRuleKind.NAME_BUILD_SUFFIX), [])),
        airflow_provider_areas=_patterns(by_kind.get(str(sql.DistRuleKind.AIRFLOW_PROVIDER_AREA), [])),
    )


def _changes(before: dist.DistRules, after: dist.DistRules, paths: list[str]) -> list[Change]:
    found: list[Change] = []
    for path in paths:
        old = _reading(before, path)
        new = _reading(after, path)
        if old != new:
            found.append(Change(path, old, new))
    return found


def _committee_patterns(rows: list[Row]) -> frozenset[tuple[str, str]]:
    return frozenset(
        (row.committee, row.pattern) for row in rows if (row.committee is not None) and (row.pattern is not None)
    )


async def _known_paths(data: db.Session) -> list[str]:
    suffix = sql.validate_instrumented_attribute(sql.Artifact.download_path_suffix)
    name = sql.validate_instrumented_attribute(sql.Artifact.artifact_path)
    result = await data.execute_query(sqlalchemy.select(suffix, name).where(suffix.is_not(None)))
    paths = [f"{dist.RELEASE_PREFIX}{directory}/{filename}" for directory, filename in result.all()]
    for held in await data.dist_held_release().all():
        paths.extend(f"{dist.RELEASE_PREFIX}{path}" for path in held.files)
    return paths


def _patterns(rows: list[Row]) -> frozenset[str]:
    return frozenset(row.pattern for row in rows if row.pattern is not None)


def _reading(rules: dist.DistRules, path: str) -> Reading | None:
    decomposed = rules.decompose_path(path)
    if decomposed is None:
        return None
    area, found, _is_dir, _filename = decomposed
    # The watcher collapses aries, sling and felix modules to their component before it looks for
    # a remap, so a remap of sling.auth reaches org.apache.sling.auth.core here as it does there
    subproject = dist.module_component(area, found.subproject) or found.subproject
    return Reading(area, found, rules.project_remap(area, subproject))


def _remaps(rows: list[Row]) -> dict[tuple[str, str | None], str]:
    return {
        (row.committee, row.subproject): row.target
        for row in rows
        if (row.committee is not None) and (row.target is not None)
    }
