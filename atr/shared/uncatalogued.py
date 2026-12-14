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

"""Releases the dist watcher couldn't place in a project, and filing them under one."""

import dataclasses
from collections.abc import Mapping, Sequence
from typing import NamedTuple, Protocol

import htpy

import atr.analysis as analysis
import atr.db as db
import atr.form as form
import atr.htm as htm
import atr.models.safe as safe
import atr.models.sql as sql
import atr.shared.projects as projects
import atr.storage as storage
import atr.storage.writers.release as release
import atr.svn.catalog as catalog
import atr.svn.dist as dist
import atr.svn.dist_rules as dist_rules
import atr.util as util

type GroupKey = tuple[str, str | None]


@dataclasses.dataclass
class Group:
    # The waiting releases of one name in one dist area
    area: str
    subproject: str | None
    releases: list[sql.DistHeldRelease]
    # The keys of the area's committee's projects, the ones the releases most likely belong to
    projects: list[str]
    # The committee asked to review the name; None once it's with the admins
    committee_key: str | None

    @property
    def key(self) -> GroupKey:
        return self.area, self.subproject

    @property
    def label(self) -> str:
        return label(self.area, self.subproject)

    @property
    def new_key(self) -> str:
        return new_key(self.area, self.subproject)


class Outcome(NamedTuple):
    # Whether an action went through, and what to tell the person who asked for it
    done: bool
    message: str
    # Set where a committee is refused something only the ATR team can sort out, so the page can
    # point them at the issue tracker
    needs_issue: bool = False


class Filer(Protocol):
    # The writes that filing a name's releases needs, as whoever is filing may make them.
    # waiting_on limits the releases to those waiting on one committee; None is every one
    waiting_on: str | None

    async def add_remap(
        self, area: str, subproject: str | None, project_key: safe.ProjectKey, versions: Sequence[str]
    ) -> None: ...

    async def catalogue(
        self,
        held_id: int,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        artifacts: Sequence[release.ArtifactInput],
    ) -> str | None: ...

    async def create_project(self, area: str, name: str, project_key: safe.ProjectKey) -> None: ...


class AdminFiler:
    def __init__(self, wafa: storage.WriteAsFoundationAdmin):
        self.waiting_on: str | None = None
        self.__wafa = wafa

    async def add_remap(
        self, area: str, subproject: str | None, project_key: safe.ProjectKey, versions: Sequence[str]
    ) -> None:
        await self.__wafa.dist_held.add_remap(area, subproject, project_key, versions)

    async def catalogue(
        self,
        held_id: int,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        artifacts: Sequence[release.ArtifactInput],
    ) -> str | None:
        return await self.__wafa.dist_held.catalogue(held_id, project_key, version_key, artifacts)

    async def create_project(self, area: str, name: str, project_key: safe.ProjectKey) -> None:
        await self.__wafa.project.create(safe.CommitteeKey(area), name, project_key)


class MemberFiler:
    def __init__(self, wacm: storage.WriteAsCommitteeMember):
        self.waiting_on: str | None = wacm.committee_key
        self.__wacm = wacm

    async def add_remap(
        self, area: str, subproject: str | None, project_key: safe.ProjectKey, versions: Sequence[str]
    ) -> None:
        await self.__wacm.dist_held.add_remap(area, subproject, project_key, versions)

    async def catalogue(
        self,
        held_id: int,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        artifacts: Sequence[release.ArtifactInput],
    ) -> str | None:
        return await self.__wacm.dist_held.catalogue(held_id, project_key, version_key, artifacts)

    async def create_project(self, area: str, name: str, project_key: safe.ProjectKey) -> None:
        # A member's new project is always their own committee's, whatever the area
        await self.__wacm.project.create(name, project_key)


async def disown(wacm: storage.WriteAsCommitteeMember, area: str, subproject: str | None) -> Outcome:
    count = await wacm.dist_held.disown(area, subproject)
    if count == 0:
        return Outcome(False, f"Nothing is waiting for {label(area, subproject)}.")
    return Outcome(
        True,
        f"Marked {util.plural(count, 'release')} of {label(area, subproject)} as not yours. ATR will re-review them.",
    )


async def file(
    filer: Filer,
    area: str,
    subproject: str | None,
    chosen: str | None,
    new_name: str | None,
) -> Outcome:
    # File every waiting release of the name under a project: the chosen one, or with none chosen
    # a new one called new_name. Nothing is written unless at least one release has a valid
    # version and an artifact. Then the new project is made where one was asked for, the remap is written where the dist
    # watcher wouldn't already send the name there, and each release is catalogued as the watcher
    # resolves it
    name = label(area, subproject)
    try:
        project_key, making = _target(area, subproject, chosen, new_name)
    except ValueError as exc:
        return Outcome(False, str(exc))
    key = str(project_key)
    async with db.session() as data:
        rows = list(await _held(data, filer.waiting_on, area, subproject).all())
        if not rows:
            return Outcome(False, f"Nothing is waiting for {name}.")
        remap = (await dist_rules.load(data)).project_remap(area, subproject)
        filed, taken = await _standing(data, project_key, rows)
        refusal = await _refusal(data, filer, name, area, key, making, remap, taken)
    fileable = [row for row in rows if _fileable(row)]
    if (refusal is None) and (not fileable):
        refusal = Outcome(False, f"None of the releases of {name} has a valid version and an artifact to file.")
    if refusal is not None:
        return refusal
    pending = [row for row in fileable if row.id not in filed]
    # A new project may yet be reached without a remap once it exists, but whether it will isn't
    # known until it does, so the remap is checked as though it were needed
    if (remap is None) and ((making is not None) or (len(await _resolved(pending, key)) < len(pending))):
        refusal = await _remap_refusal(filer, name, area, subproject, key)
        if refusal is not None:
            return refusal
    if making is not None:
        await filer.create_project(area, making, project_key)
    # The watcher is asked where each release goes here and again when cataloguing, since the
    # remap written between the two changes the answer
    if (remap is None) and (len(await _resolved(pending, key)) < len(pending)):
        await filer.add_remap(area, subproject, project_key, [row.version for row in pending])
    failed = [f"{row.version} (no valid version or artifact)" for row in rows if row not in fileable]
    failed += await _catalogue(filer, fileable, key, filed)
    count = len(rows) - len(failed)
    message = f"Filed {util.plural(count, 'release')} of {name} under {key}."
    if failed:
        message += f" Not filed: {'; '.join(failed)}."
    return Outcome(count > 0, message)


async def groups(committee_key: str | None = None) -> list[Group]:
    # The names with releases waiting: every one, or those waiting on one committee
    via = sql.validate_instrumented_attribute
    async with db.session() as data:
        query = _held(data, committee_key)
        rows = await query.order_by(via(sql.DistHeldRelease.released).desc(), via(sql.DistHeldRelease.id)).all()
        by_name: dict[GroupKey, Group] = {}
        for row in rows:
            group = by_name.get((row.area, row.subproject))
            if group is None:
                projects = await data.project(committee_key=row.area, _committee=False).all()
                keys = sorted(project.key for project in projects)
                group = Group(row.area, row.subproject, [], keys, row.committee_key)
                by_name[group.key] = group
            group.releases.append(row)
    return sorted(by_name.values(), key=lambda group: group.label)


def label(area: str, subproject: str | None) -> str:
    return f"{area}/{subproject}" if subproject else area


def new_key(area: str, subproject: str | None) -> str:
    # The key a new project for the name is given: the name, prefixed with its area
    if subproject is None:
        return area
    bare = dist.candidate_keys(area, subproject)[0]
    return bare if bare.startswith(f"{area}-") else f"{area}-{bare}"


def table(
    waiting: Sequence[Group],
    action: str,
    hidden: Mapping[str, str],
    second: Mapping[GroupKey, htm.Element],
) -> htm.Element:
    # One row per name. action is where File posts, hidden what every row's form carries besides
    # its own area and name, and second each row's other button where it has one, which differs by who is looking
    return htpy.table(".table.table-sm.align-top")[
        htpy.thead[
            htpy.tr[
                htpy.th["Name"],
                htpy.th["Versions"],
                htpy.th["Files"],
                htpy.th["File under"],
                htpy.th["New project name"],
                htpy.th["Actions"],
            ]
        ],
        htpy.tbody[
            [
                _row(group, f"uncatalogued-file-{index}", action, hidden, second.get(group.key))
                for index, group in enumerate(waiting)
            ]
        ],
    ]


async def _catalogue(
    filer: Filer, rows: list[sql.DistHeldRelease], key: str, filed: dict[int, catalog.ResolvedRelease]
) -> list[str]:
    # Catalogue each release as the dist watcher resolves it, and finish those in filed, which the
    # project already has. Returns the ones that weren't filed, each with why
    resolved = {**await _resolved([row for row in rows if row.id not in filed], key), **filed}
    failed: list[str] = []
    for row in rows:
        if (row.id is None) or (row.id not in resolved):
            failed.append(f"{row.version} (the dist watcher would not catalogue it under {key})")
            continue
        project_key, version_key, artifacts = resolved[row.id]
        try:
            failure = await filer.catalogue(row.id, project_key, version_key, artifacts)
        except storage.AccessError as exc:
            failure = str(exc)
        if failure is not None:
            failed.append(f"{row.version} ({failure})")
    return failed


def _fileable(row: sql.DistHeldRelease) -> bool:
    try:
        safe.VersionKey(row.version)
    except ValueError:
        return False
    return bool(catalog.held_artifacts(row.area, row.subproject, row.version, row.files, row.commits))


def _files(group: Group) -> htm.Element:
    # One file by name and a count of the rest, which open below it. Names only, with the full
    # path as hover text, so opening the list lengthens the row without widening the column
    paths = [path for held in group.releases for path in held.files]
    if not paths:
        return htpy.span(".text-muted")["None"]
    first = next((path for path in paths if analysis.is_artifact(path)), paths[0])
    rest = [path for path in paths if path != first]
    shown = htpy.span(title=first)[first.rsplit("/", 1)[-1]]
    if not rest:
        return htpy.span(".text-nowrap")[shown]
    return htpy.details(".text-nowrap")[
        htpy.summary[shown, htpy.span(".text-muted")[f" +{len(rest)} more"]],
        [htpy.div(".ms-3", title=path)[path.rsplit("/", 1)[-1]] for path in rest],
    ]


def _held(
    data: db.Session,
    waiting_on: str | None,
    area: db.Opt[str] = db.NOT_SET,
    subproject: db.Opt[str | None] = db.NOT_SET,
) -> db.Query[sql.DistHeldRelease]:
    # The waiting releases a filer may see. A waiting_on of None means every release, which is
    # not what committee_key=None means to the query: that is only the ones with the admins
    if waiting_on is None:
        return data.dist_held_release(area=area, subproject=subproject)
    return data.dist_held_release(area=area, subproject=subproject, committee_key=waiting_on)


def _only_target(change: dist_rules.Change) -> bool:
    # Whether the path keeps its area, name and version, so that only the remap's project moves
    if (change.before is None) or (change.after is None):
        return False
    return change.before._replace(target=None) == change.after._replace(target=None)


async def _refusal(
    data: db.Session,
    filer: Filer,
    name: str,
    area: str,
    key: str,
    making: str | None,
    remap: str | None,
    taken: list[str],
) -> Outcome | None:
    # Why the name's releases can't be filed under the project, checked before anything is written
    if (remap is not None) and (remap != key):
        return Outcome(False, f"A dist watcher rule already sends {name} to {remap}.")
    if taken:
        # A project holds one release per version, so the files of a second can't be filed under it
        message = f"Project {key} already has {', '.join(taken)}, so nothing was filed."
        return Outcome(False, message, needs_issue=filer.waiting_on is not None)
    exists = await data.project(key=key).get() is not None
    if exists and (making is not None):
        return Outcome(False, f"Project {key} already exists. Choose it from the list to file under it.")
    if (not exists) and (making is None):
        return Outcome(False, f"There is no project {key}.")
    if (making is not None) and (await data.committee(key=area).get() is None):
        return Outcome(False, f"There is no committee {area} to own a new project.")
    return None


async def _remap_refusal(filer: Filer, name: str, area: str, subproject: str | None, key: str) -> Outcome | None:
    # Why the remap sending the name to the project can't be written: it would change how the
    # dist watcher reads a path besides the name's own waiting files. A rule like that is for the
    # admins to weigh up on the dist watcher rules page, where they see every path it changes
    proposed = dist_rules.Row(str(sql.DistRuleKind.PROJECT_REMAP), area, subproject, None, key)
    async with db.session() as data:
        rules = await data.dist_rule(enabled=True).all()
        changes = await dist_rules.changes(data, [*(dist_rules.as_row(rule) for rule in rules), proposed])
        held = await data.dist_held_release(area=area, subproject=subproject).all()
        # Unannounced ones too, since the changes are read from every artifact
        filed = await data.artifact(project_key=key, _unannounced=True).all()
    own = {f"{dist.RELEASE_PREFIX}{path}" for row in held for path in row.files}
    # A path already catalogued under the project, and read the same apart from the remap, ends up
    # where it already is
    under_project = {
        f"{dist.RELEASE_PREFIX}{artifact.download_path_suffix}/{artifact.artifact_path}"
        for artifact in filed
        if artifact.download_path_suffix is not None
    }
    others = [
        change.path.removeprefix(dist.RELEASE_PREFIX)
        for change in changes
        if (change.path not in own) and not ((change.path in under_project) and _only_target(change))
    ]
    if not others:
        return None
    message = (
        f"A dist watcher rule sending {name} to {key} would also change how ATR reads "
        f"{util.plural(len(others), 'other dist path')}, such as {others[0]}, so nothing was filed."
    )
    return Outcome(False, message, needs_issue=filer.waiting_on is not None)


async def _resolved(rows: list[sql.DistHeldRelease], key: str) -> dict[int, catalog.ResolvedRelease]:
    # The releases the dist watcher would catalogue under the project as things stand, by row id,
    # each as the project, version and artifacts it would record
    resolved: dict[int, catalog.ResolvedRelease] = {}
    async with db.session() as data:
        rules = await dist_rules.load(data)
        for row in rows:
            found = await catalog.resolve_held(
                rules, data, row.area, row.subproject, row.version, row.files, row.commits
            )
            if (row.id is not None) and (found is not None) and (str(found.project_key) == key):
                resolved[row.id] = found
    return resolved


def _row(
    group: Group, form_id: str, action: str, carried: Mapping[str, str], second: htm.Element | None
) -> htm.Element:
    # The inputs sit in their own cells and join the row's form by its id. A new project can't be
    # offered where one with its key exists
    # TODO: an admin can only choose from the area's committee's projects, so a name that belongs
    # to another committee's project, or to an area with no committee, can't be filed from here.
    # Nothing has needed it yet, so the wider choice can wait
    key_taken = group.new_key in group.projects
    file_form = htpy.form(f"#{form_id}.mb-0.d-inline", method="post", action=action)[
        form.csrf_input(),
        [htpy.input(type="hidden", name=name, value=value) for name, value in carried.items()],
        htpy.input(type="hidden", name="area", value=group.area),
        htpy.input(type="hidden", name="subproject", value=group.subproject or ""),
        htpy.button(".btn.btn-sm.btn-primary", type="submit")["File"],
    ]
    return htpy.tr[
        htpy.td[
            htpy.code[group.label],
            htpy.div(".text-muted.small")["With the admins"] if (group.committee_key is None) else "",
        ],
        htpy.td[", ".join(held.version for held in group.releases)],
        htpy.td[_files(group)],
        htpy.td[
            htpy.select(
                ".form-select.form-select-sm",
                name="project_key",
                form=form_id,
                aria_label=f"Project for {group.label}",
                data_name_input=f"{form_id}-name",
            )[
                # A new project leads, so a release is never filed under the main one by default.
                # Where a project already has the key a new one would, that one is chosen
                [htpy.option(value="")[f"New project: {group.new_key}"]] if not key_taken else [],
                [htpy.option(value=key, selected=(key == group.new_key))[key] for key in group.projects],
            ]
        ],
        htpy.td[
            htpy.input(
                f"#{form_id}-name.form-control.form-control-sm",
                type="text",
                name="display_name",
                placeholder="Only for a new project",
                form=form_id,
                aria_label=f"Name of a new project for {group.label}",
                disabled=key_taken,
            )
        ],
        htpy.td(".text-nowrap")[file_form, second or ""],
    ]


async def _standing(
    data: db.Session, project_key: safe.ProjectKey, rows: list[sql.DistHeldRelease]
) -> tuple[dict[int, catalog.ResolvedRelease], list[str]]:
    # How the project stands on the versions waiting. First, by row id, the releases it already
    # has with the row's own artifacts, left by a filing that failed part way and finished by
    # filing again. Then the versions it has as some other release, which can't be filed
    filed: dict[int, catalog.ResolvedRelease] = {}
    taken: list[str] = []
    for row in rows:
        existing = await catalog.catalogued_release(data, str(project_key), row.version)
        if (existing is None) or (row.id is None):
            continue
        artifacts = catalog.held_artifacts(row.area, row.subproject, row.version, row.files, row.commits)
        names = {artifact.artifact_path for artifact in artifacts}
        has = await data.artifact(release_key=existing.key, _unannounced=True).all()
        if names and (existing.phase == sql.ReleasePhase.RELEASE) and (names <= {a.artifact_path for a in has}):
            filed[row.id] = catalog.ResolvedRelease(project_key, safe.VersionKey(existing.version), artifacts)
        else:
            taken.append(row.version)
    return filed, taken


def _target(
    area: str, subproject: str | None, chosen: str | None, new_name: str | None
) -> tuple[safe.ProjectKey, str | None]:
    # The key to file under, and for a new project the name it's to have
    making: str | None = None
    if chosen is None:
        try:
            making = projects.validate_display_name(new_name or "")
        except ValueError as exc:
            raise ValueError(f"New project name: {exc}") from exc
    try:
        return safe.ProjectKey(chosen or new_key(area, subproject)), making
    except ValueError as exc:
        raise ValueError(f"Not a valid project key: {exc}") from exc
