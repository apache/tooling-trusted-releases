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

"""ECMA-428 CLE document generator for ATR.

Reads from `LifecycleEvent` rows and renders to ECMA-428 format
via the `atr.cle` data model. ATR-specific concerns (PURL identifier,
Apache license, support policy id, cycle-name semver bounds) live here;
the spec-level data model lives in `cle`.

Internal `LifecycleEventType` values map to spec event types as:

    release  -> released
    archive  -> endOfDistribution
    eod      -> endOfDevelopment
    eos      -> endOfSupport
    eol      -> endOfLife
    withdraw -> withdrawn

Per ECMA-428 section 7.9, a `withdrawn` event retracts the *publication*
of a previously-emitted event - typically a correction. The withdrawn
event itself and the targeted event both remain in the document; the
withdrawal references its target via the `eventId` field. ATR mostly uses
it for corrections to previously-published cycle dates (see
policy.edit_cycle_dates).

We don't use endOfMarketing, supersededBy, or componentRenamed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import atr.cycles as cycles
import atr.models.cle as cle
import atr.models.sql as sql
import atr.purl as purl

if TYPE_CHECKING:
    import datetime
    from collections.abc import Iterable

CLE_SCHEMA_URL: Final[str] = cle.CLE_SCHEMA_URL

_SUPPORT_DEFAULT_DESCRIPTION: Final[str] = "Apache project community support"
_SUPPORT_DEFAULT_ID: Final[str] = "default"


def project_document(
    project: sql.Project,
    events: Iterable[sql.LifecycleEvent],
    releases: Iterable[sql.Release],
    *,
    now: datetime.datetime,
) -> dict[str, Any]:
    """Generate a CLE document covering every event for a project.

    This is the canonical form per ECMA-428: one document per component.
    `releases` are needed to resolve version strings and cycle release sets
    at render time.
    """
    return _document(project, list(events), list(releases), now=now)


def release_document(
    project: sql.Project,
    release: sql.Release,
    events: Iterable[sql.LifecycleEvent],
    *,
    now: datetime.datetime,
) -> dict[str, Any]:
    """Generate a CLE document filtered to a single release.

    `events` should already be filtered by the caller to those touching the
    release: events with `version_key == release.key`, plus the cycle's
    eod/eos/eol events. The document still has the component-level shape
    ECMA-428 prescribes; the filtering is a derived view.
    """
    return _document(project, list(events), [release], now=now)


def release_documents(
    project: sql.Project,
    releases: Iterable[sql.Release],
    events: Iterable[sql.LifecycleEvent],
    *,
    now: datetime.datetime,
) -> dict[str, dict[str, Any]]:
    """Generate a `release_document` for every released version, keyed by version.

    For callers rendering a whole project at once. The per-release filter that
    `release_document` asks of its caller is applied here by partitioning the
    events once, rather than rescanning them for each release. Records outside
    the released phase are skipped, since CLE only resolves for those.
    """
    by_version: dict[str, list[sql.LifecycleEvent]] = {}
    by_cycle: dict[str, list[sql.LifecycleEvent]] = {}
    for event in events:
        if event.version_key is not None:
            by_version.setdefault(event.version_key, []).append(event)
        elif event.cycle_key is not None:
            by_cycle.setdefault(event.cycle_key, []).append(event)
    documents: dict[str, dict[str, Any]] = {}
    for release in releases:
        if release.phase is not sql.ReleasePhase.RELEASE:
            continue
        touching = by_version.get(release.key, []) + by_cycle.get(release.cycle_key, [])
        documents[release.version] = release_document(project, release, touching, now=now)
    return documents


def _definitions_for(
    events: list[cle.CleEvent],
) -> dict[str, list[cle.SupportDefinition]] | None:
    """Build the document's `definitions.support` block, if any event needs it.

    The default support policy is currently the only one ATR emits.
    """
    if any(isinstance(e, cle.EndOfDevelopmentEvent | cle.EndOfSupportEvent) for e in events):
        return {
            "support": [
                cle.SupportDefinition(
                    id=_SUPPORT_DEFAULT_ID,
                    description=_SUPPORT_DEFAULT_DESCRIPTION,
                ),
            ],
        }
    return None


def _document(
    project: sql.Project,
    events: list[sql.LifecycleEvent],
    releases: list[sql.Release],
    *,
    now: datetime.datetime,
) -> dict[str, Any]:
    releases_by_key = {r.key: r for r in releases}
    visible = [r for r in releases if not r.is_embargoed]
    releases_by_cycle = _releases_by_cycle(visible)
    # Spec id is the db id, so events without one can't be rendered.
    cle_events = [
        _to_cle_event(project, event, releases_by_key, releases_by_cycle) for event in events if event.id is not None
    ]
    single_release = None
    if len(visible) == 1:
        single_release = visible[0]
    doc = cle.CleDocument.from_events(
        identifier=_identifier(project, single_release),
        events=cle_events,
        definitions=_definitions_for(cle_events),
        now=now,
    )
    return doc.to_dict()


def _identifier(project: sql.Project, release: sql.Release | None = None) -> str:
    """Render the project as a Package-URL, `pkg:software-id/apache.org/<project_key>[@<version>]`.

    Per-distribution PURLs (`pkg:maven/...`, `pkg:pypi/...`) are on the release's catalog
    entry, not on the lifecycle doc.
    """
    return purl.software_id(project.key, None if release is None else release.version)


def _release_for(event: sql.LifecycleEvent, releases_by_key: dict[str, sql.Release]) -> sql.Release:
    """Resolve the release a version-scoped event refers to.

    Raises if the event has no version_key set, or if its version_key
    isn't in `releases_by_key`.
    """
    if event.version_key is None:
        raise ValueError(f"{event.event} event requires version_key")
    release = releases_by_key.get(event.version_key)
    if release is None:
        raise ValueError(f"{event.event} event references unknown release {event.version_key}")
    return release


def _releases_by_cycle(releases: list[sql.Release]) -> dict[str, list[sql.Release]]:
    grouped: dict[str, list[sql.Release]] = {}
    for release in releases:
        grouped.setdefault(release.cycle_key, []).append(release)
    return grouped


def _semver_bounds_for_cycle_name(name: str) -> tuple[str, str] | None:
    """Derive (floor, ceiling) semver bounds from a cycle name prefix.

    Accepts numeric prefixes with optional trailing wildcards: "2", "2.1",
    "2.x", "2.1.x" all resolve. Full version strings ("1.2.3"), non-numeric
    names ("default"), and unusually shaped names ("2.x.0") return None.
    """
    parts = name.split(".")
    while parts and parts[-1].lower() == "x":
        parts.pop()
    if not parts or len(parts) >= 3:
        return None
    nums: list[int] = []
    for part in parts:
        if not part.isdigit():
            return None
        nums.append(int(part))
    floor_parts = list(nums)
    while len(floor_parts) < 3:
        floor_parts.append(0)
    floor = ".".join(str(n) for n in floor_parts)
    ceiling_parts = list(nums)
    ceiling_parts[-1] += 1
    while len(ceiling_parts) < 3:
        ceiling_parts.append(0)
    ceiling = ".".join(str(n) for n in ceiling_parts)
    return floor, ceiling


def _to_cle_event(
    project: sql.Project,
    event: sql.LifecycleEvent,
    releases_by_key: dict[str, sql.Release],
    releases_by_cycle: dict[str, list[sql.Release]],
) -> cle.CleEvent:
    """Convert a `sql.LifecycleEvent` row to a typed `cle` event.

    VERS ranges are resolved here from cycle membership and project version
    method; `cle` treats them as opaque strings.
    """
    if event.id is None:
        raise ValueError("LifecycleEvent.id is required for CLE rendering")
    references = list(event.reference_urls or [])

    if event.event is sql.LifecycleEventType.RELEASE:
        release = _release_for(event, releases_by_key)
        return cle.ReleasedEvent(
            id=event.id,
            effective=event.effective,
            published=event.published,
            references=references,
            version=release.version,
            license="Apache-2.0",
        )

    if event.event is sql.LifecycleEventType.ARCHIVE:
        release = _release_for(event, releases_by_key)
        return cle.EndOfDistributionEvent(
            id=event.id,
            effective=event.effective,
            published=event.published,
            references=references,
            versions=[_vers_literal(project, release.version)],
        )

    if event.event in (
        sql.LifecycleEventType.EOD,
        sql.LifecycleEventType.EOS,
        sql.LifecycleEventType.EOL,
    ):
        if event.cycle_key is None:
            raise ValueError(f"{event.event} event requires cycle_key")
        cycle_name = event.cycle_key.removeprefix(f"{project.key}-")
        cycle_releases = releases_by_cycle.get(event.cycle_key, [])
        versions = [_vers_for_cycle(project, cycle_name, cycle_releases)]
        if event.event is sql.LifecycleEventType.EOD:
            return cle.EndOfDevelopmentEvent(
                id=event.id,
                effective=event.effective,
                published=event.published,
                references=references,
                versions=versions,
                support_id=_SUPPORT_DEFAULT_ID,
            )
        if event.event is sql.LifecycleEventType.EOS:
            return cle.EndOfSupportEvent(
                id=event.id,
                effective=event.effective,
                published=event.published,
                references=references,
                versions=versions,
                support_id=_SUPPORT_DEFAULT_ID,
            )
        return cle.EndOfLifeEvent(
            id=event.id,
            effective=event.effective,
            published=event.published,
            references=references,
            versions=versions,
        )

    if event.event is sql.LifecycleEventType.WITHDRAW:
        if event.target_event_id is None:
            raise ValueError("withdraw event requires target_event_id")
        return cle.WithdrawnEvent(
            id=event.id,
            effective=event.effective,
            published=event.published,
            references=references,
            event_id=event.target_event_id,
        )

    raise ValueError(f"unsupported lifecycle event type: {event.event}")


def _vers_for_cycle(project: sql.Project, cycle_name: str, cycle_releases: list[sql.Release]) -> str:
    """Render a VERS range covering a cycle.

    SEMVER projects emit a forward-looking semver range derived from the
    cycle name (e.g. cycle "2.x" becomes `>=2.0.0|<3.0.0`), so the range
    covers future versions added to the cycle as well as current ones.

    SIMPLE and CALVER projects fall back to a literal list of every version
    currently in the cycle - or a wildcard for empty cycles - because we
    don't have range semantics for those schemes.
    """
    scheme = _vers_scheme(project)
    if project.version_method is sql.VersionMethod.SEMVER:
        bounds = _semver_bounds_for_cycle_name(cycle_name)
        if bounds is not None:
            floor, ceiling = bounds
            return f"vers:{scheme}/>={floor}|<{ceiling}"
    if not cycle_releases:
        return f"vers:{scheme}/*"
    constraints = "|".join(_vers_version(project, r.version) for r in cycle_releases)
    return f"vers:{scheme}/{constraints}"


def _vers_literal(project: sql.Project, version: str) -> str:
    """Render a VERS range matching exactly one version."""
    return f"vers:{_vers_scheme(project)}/{_vers_version(project, version)}"


def _vers_scheme(project: sql.Project) -> str:
    """Pick a VERS versioning scheme for a project.

    SEMVER projects emit `semver`. SIMPLE and CALVER fall back to `generic`;
    calver support is deferred.
    """
    if project.version_method is sql.VersionMethod.SEMVER:
        return "semver"
    return "generic"


def _vers_version(project: sql.Project, version: str) -> str:
    """Spell a version the way its VERS scheme expects.

    Semver names whole versions, so a project whose releases are numbered 3.0 has
    them written as 3.0.0. A version that doesn't parse is left as it is.
    """
    if project.version_method is not sql.VersionMethod.SEMVER:
        return version
    parsed = cycles.semver_parse(version)
    return str(parsed) if (parsed is not None) else version
