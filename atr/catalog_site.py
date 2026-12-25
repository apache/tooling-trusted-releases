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

"""Renders the release catalogue out to a directory of static files.

The dynamic ``/catalog/<project>`` page is rebuilt here as a standalone,
three-level site (committee, then project, then release version) that can be
served from a separate host with no application behind it. The data is the
same as the page - ``catalog.assemble`` for the versions and their artifacts,
``cle.project_document`` for the per-project lifecycle feed - so this module
only adds the file layout and the rendering.
"""

import asyncio
import collections
import dataclasses
import datetime
import itertools
import json
import pathlib
import re
import shutil
import urllib.parse
import uuid
from collections.abc import Awaitable, Container, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Any, Final

import aiofiles.os
import aioshutil
import jinja2
import sqlmodel
import strictyaml

import atr.classify as classify
import atr.cle as cle
import atr.constants as constants
import atr.cycles as cycles
import atr.db as db
import atr.db.interaction as interaction
import atr.log as log
import atr.metadata as metadata
import atr.metrics as metrics
import atr.models.api as api
import atr.models.args as args
import atr.models.results as results
import atr.models.safe as safe
import atr.models.sql as sql
import atr.models.validation as validation
import atr.paths as paths
import atr.registry as registry
import atr.sbom.heatmap as heatmap
import atr.shared.catalog as catalog
import atr.storage as storage
import atr.util as util

_TEMPLATES_DIR: Final = pathlib.Path(__file__).parent / "templates" / "catalog_site"
_ENVIRONMENT: Final = jinja2.Environment(
    # The app's own template root comes second, so the site can include the shared
    # footer while its own templates keep resolving by their bare names
    loader=jinja2.ChoiceLoader(
        [
            jinja2.FileSystemLoader(str(_TEMPLATES_DIR)),
            jinja2.FileSystemLoader(str(_TEMPLATES_DIR.parent)),
        ]
    ),
    autoescape=jinja2.select_autoescape(["html"]),
    undefined=jinja2.StrictUndefined,
)
# The footer states the running ATR version, the same as the main site's footer.
_ENVIRONMENT.globals["version"] = metadata.version
_ENVIRONMENT.globals["commit"] = metadata.commit
# The footer stamps the render time, so it's evaluated per page rather than at import.
_ENVIRONMENT.globals["last_updated"] = lambda: datetime.datetime.now(datetime.UTC).strftime("%d %b %Y %H:%M UTC")
# The site is static, so its links back into ATR have to be absolute. They follow the
# generating instance's host, which keeps a staging catalog pointing at staging ATR.
_ENVIRONMENT.globals["atr_url"] = lambda: util.absolute_url("/")

# ATR's own stylesheets and the certified badge, copied under the site's assets/
# so the pages carry the app's look with nothing resolving back to the server.
# atr.css references ../webfonts relative to itself, so the fonts sit alongside.
_STATIC_DIR: Final = pathlib.Path(__file__).parent / "static"
_ASSETS: Final[tuple[str, ...]] = (
    "css/normalize.css",
    "css/atr.css",
    "css/bootstrap.custom.css",
    "css/heatmap.css",
    "webfonts/inter-v.woff2",
    "webfonts/inter-vi.woff2",
    "webfonts/jost-v.woff2",
    "webfonts/bootstrap-icons.woff",
    "webfonts/bootstrap-icons.woff2",
    "svg/atr_certified_badge.svg",
    "svg/atr_logo.svg",
    "svg/apache_incubator.svg",
    "svg/ASF_short-horizontal-color.svg",
    # The front page reuses the app's card filter, so the same script comes along
    "js/src/card-grid.js",
    "js/src/heatmap-table.js",
    "js/src/heatmap-columns.js",
    "js/src/heatmap-filters.js",
    "js/src/heatmap-city.js",
    "js/src/heatmap-city-layout.js",
    "js/src/heatmap-city-scene.js",
    "js/min/three.min.js",
    "js/min/OrbitControls.js",
    "licenses/LICENSE-three.js.txt",
    "licenses/LICENSE-Alpha-Omega-Heatmap.txt",
    # Bootstrap drives the navbar's collapse and the ASF dropdown, same as the app
    "js/min/bootstrap.bundle.min.js",
)

# The icon stylesheet names its fonts by the app's /static path, so the site's copy is
# written with them pointed at the fonts beside it.
_ICON_STYLESHEET: Final = "css/bootstrap-icons.min.css"
_ICON_FONTS_IN_APP: Final = "/static/webfonts/"
_ICON_FONTS_IN_SITE: Final = "../webfonts/"

_LIVE_PROJECT_STATUSES: Final[frozenset[sql.ProjectStatus]] = frozenset(
    {sql.ProjectStatus.ACTIVE, sql.ProjectStatus.STANDING}
)

# The Incubator holds no releases of its own. Its page is an index of the podlings
# instead, so the podlings are catalogued there rather than on the front page.
_INCUBATOR_COMMITTEE_KEY: Final = "incubator"
_ENVIRONMENT.globals["incubator_key"] = _INCUBATOR_COMMITTEE_KEY

# The Attic holds the projects of PMCs the board has dissolved. They reach it either as
# the Attic's own projects or under a committee that kept its key, so its page merges both.
_ATTIC_COMMITTEE_KEY: Final = "attic"
_ENVIRONMENT.globals["attic_key"] = _ATTIC_COMMITTEE_KEY

# Nobody maintains a dissolved PMC's projects but the Attic, so that's who the feed
# names. The Attic has no dev list - general@ is its public one.
_ATTIC_MAINTAINER: Final[dict[str, str]] = {
    "mbox": f"mailto:general@{_ATTIC_COMMITTEE_KEY}.apache.org",
    "name": "Apache Attic PMC",
}

# Both index the rest of the catalogue rather than releases of their own, so their
# pages are written once the walk has been through every committee.
_INDEXING_COMMITTEE_KEYS: Final[frozenset[str]] = frozenset({_ATTIC_COMMITTEE_KEY, _INCUBATOR_COMMITTEE_KEY})
_ENVIRONMENT.globals["indexing_keys"] = _INDEXING_COMMITTEE_KEYS

# Tooling isn't a PMC. The committee is a stand-in we invent for ourselves to test with, so
# it has no page on projects.apache.org and its projects are kept out of the summary feeds
# that site is built from.
_TOOLING_COMMITTEE_KEY: Final = "tooling"

# These projects have a PMC but never cut releases of their own, so they're left out of the
# project feed. They still get a project.json each. The Attic is matched by project key, since
# the committee also holds retired projects that did release.
_NON_RELEASING_PROJECT_KEYS: Final[frozenset[str]] = frozenset(
    {"attic", "comdev-community-development", "gump", "whimsy"}
)

# The directory the PURL explainer lives in. ASF PURLs sit straight under apache.org, so
# there's no bare prefix to land on; the explainer gets a fixed path of its own instead,
# alongside the committee and project directories. No committee or project is keyed this.
_PURL_PAGE_PATH: Final = "purl"

# The directory the metrics pages and their dated results live in, another fixed path
# beside the committee and project directories. No committee or project is keyed this.
_METRICS_PAGE_PATH: Final = "metrics"

# A line break in a rendered page, with the indentation and blank lines around it.
_LINE_PADDING: Final = re.compile(r"[ \t]*\n\s*")

# The most a single RewriteCond lists of values, in characters. A release with more gets
# further conditions, each with its own rule.
_HTACCESS_VALUES_LENGTH: Final = 4000

# The version a PURL can ask for in place of a real one, resolved per project to its
# newest release by the project directory's .htaccess.
_LATEST_VERSION: Final = "latest"

# The `class` qualifier abbreviates an artifact's stored classification to the short token
# filenames use. Only the primary-artifact classes appear; sbom and metadata are companions.
_CLASS_QUALIFIER: Final[dict[str, str]] = {
    classify.FileType.SOURCE.value: "src",
    classify.FileType.BINARY.value: "bin",
    classify.FileType.DOCS.value: "docs",
}

# Every ASF release is under the Apache License 2.0, so the summary feed stamps it rather
# than carrying over a project's DOAP licence, which can't be relied on to be right.
_ASF_LICENSE_URL: Final = "https://www.apache.org/licenses/LICENSE-2.0.txt"

# Placeholder category tokens the DOAP import left behind. They mean "nothing was set", so
# they're dropped rather than published as if they were real categories.
_JUNK_CATEGORIES: Final[frozenset[str]] = frozenset({"no-tlp-doap", "new_category"})

# Stands in for a missing release date when sorting the summary feed, so an undated
# historical release sinks below the dated ones instead of breaking the comparison.
_EPOCH: Final = datetime.datetime.min.replace(tzinfo=datetime.UTC)

# The public summary of the catalogue, one entry per project, written at the site root.
# projects.apache.org is built from it. Incubating podlings are left out until they
# graduate; they go in the podling file instead.
_PROJECT_RELEASES_FILE: Final = "project_releases.json"

# The same summary for incubating podlings. A podling graduates by ceasing to be one, at
# which point it moves to the project file on the next rebuild.
_PODLING_RELEASES_FILE: Final = "podling_releases.json"

# Each entry in the two feeds, written again beside the project's page as a file of its own.
_PROJECT_DOCUMENT_FILE: Final = "project.json"

# Each committee's recent activity, written beside its page as JSON and YAML: every current
# release plus any released in the last ninety days, and the archivals of the last ninety
# days, project by project. A board report covers a quarter, so that is how far back we go.
_ACTIVITY_FILE: Final = "activity"
_ACTIVITY_ARCHIVAL_WINDOW: Final = datetime.timedelta(days=90)
# strictyaml needs telling that an empty section is a list, or it refuses to write one
_ACTIVITY_ARCHIVAL_ENTRY: Final = strictyaml.Map(
    {strictyaml.Optional("date"): strictyaml.Str(), "project": strictyaml.Str(), "version": strictyaml.Str()}
)
_BINDING_VOTES_SCHEMA: Final = strictyaml.Map(
    {"yes": strictyaml.Int(), "no": strictyaml.Int(), "abstain": strictyaml.Int()}
)
_CAP_POLICY_ENTRY: Final = strictyaml.Map(
    {
        "action": strictyaml.Str(),
        strictyaml.Optional("approved"): strictyaml.Str(),
        strictyaml.Optional("permalink"): strictyaml.Str(),
    }
)
_ACTIVITY_RELEASE_ENTRY: Final = strictyaml.Map(
    {
        strictyaml.Optional("date"): strictyaml.Str(),
        "project": strictyaml.Str(),
        "version": strictyaml.Str(),
        "via_atr": strictyaml.Bool(),
        strictyaml.Optional("vote_thread_url"): strictyaml.Str(),
        strictyaml.Optional("configured_duration_hours"): strictyaml.Int(),
        strictyaml.Optional("actual_duration_hours"): strictyaml.Float(),
        strictyaml.Optional("binding_votes"): _BINDING_VOTES_SCHEMA,
        strictyaml.Optional("early_reason"): strictyaml.Str(),
    }
)
_ACTIVITY_SCHEMA: Final = strictyaml.Map(
    {
        "pmc": strictyaml.Str(),
        "name": strictyaml.Str(),
        "generated": strictyaml.Str(),
        "archived_since": strictyaml.Str(),
        "releases": strictyaml.EmptyList() | strictyaml.Seq(_ACTIVITY_RELEASE_ENTRY),
        "archivals": strictyaml.EmptyList() | strictyaml.Seq(_ACTIVITY_ARCHIVAL_ENTRY),
        "cap_policies": strictyaml.EmptyList() | strictyaml.Seq(_CAP_POLICY_ENTRY),
    }
)


# Ordered on the name first, so a card's projects sort the way they read
@dataclasses.dataclass(order=True)
class _ProjectLink:
    name: str
    # Relative to the site root
    target: str


@dataclasses.dataclass
class _AtticProject:
    # One retired project on the Attic page, opening at its archive
    name: str
    href: str
    release_count: int
    last_date: datetime.datetime | None


@dataclasses.dataclass
class _AtticEntry:
    # A dissolved PMC (or one of the Attic's own projects), with the subprojects it kept
    name: str
    href: str
    retired: datetime.datetime | None
    release_count: int
    last_date: datetime.datetime | None
    subprojects: list[_AtticProject]


@dataclasses.dataclass
class _CommitteeSummary:
    release_count: int
    archived_count: int
    latest_date: datetime.datetime | None
    projects: list[_ProjectLink]
    # Shown in place of the release count: the Incubator and Attic index committees, not releases
    caption: str | None = None


@dataclasses.dataclass
class _SubprojectSummary:
    release_count: int
    latest_date: datetime.datetime | None
    has_archived: bool
    archived_count: int
    # The most recent archived release's date, for a subproject with nothing current left
    last_archived_date: datetime.datetime | None


@dataclasses.dataclass
class _ReleaseSummary:
    version: str
    # The announce date, or the draft date for a historical release we've no announce
    # date for; null when we hold neither.
    date: datetime.datetime | None


def applicable_heatmap(snapshot: results.SBOMHeatmap | None, version: api.CatalogVersion) -> results.SBOMHeatmap | None:
    if (snapshot is None) or (snapshot.analysis_version != heatmap.ANALYSIS_VERSION):
        return None
    sboms = catalog.sbom_urls(version)
    if sboms and (sboms == {sbom.artifact_path: sbom.sbom_url for sbom in snapshot.sboms}):
        return snapshot
    return None


async def generate_all(data: db.Session) -> None:
    """Rebuild every page, overwriting in place so the site stays servable throughout."""
    site_dir = paths.get_catalog_site_dir()
    await _write_assets(site_dir)
    # Fixed, deploy-time pages that sit beside the assets rather than under a committee.
    await _write_purl_landing(site_dir)
    # The metrics pages come from results already saved, so a new site carries them and
    # their history without waiting for the next report.
    await _guarded_write("metrics pages", publish_metrics())
    # The indexes link a single-project committee straight to that project, so they
    # need its projects alongside it.
    committees = await data.committee(_projects=True).all()
    # The summary feeds don't depend on the page tree, so they're written first. The page
    # walk below can take long enough that a worker is recycled out from under it before it
    # finishes; writing the feeds up front means they land regardless of whether the walk
    # runs to completion.
    await _guarded_write("release summary feeds", _write_project_releases(data, committees, site_dir))
    written = await _write_committee_pages(data, committees, site_dir)
    await _write_index_pages(data, site_dir, written)
    # Every committee and every project holds a directory here. Keyed off all of them
    # rather than the ones written, so a page that failed to render keeps what it had
    keep = {committee.key for committee in committees}
    keep |= {project.key for committee in committees for project in committee.projects}
    await _prune_directories(site_dir, keep | {"assets", _PURL_PAGE_PATH, _METRICS_PAGE_PATH})
    log.info(f"Rebuilt catalog site for {len(written)} of {len(committees)} committees")


async def publish_metrics() -> bool:
    """Write the metrics pages and every dated result, from the results saved in state.

    The newest result is the one the pages show. With none saved yet there's nothing
    to write. Returns whether the metrics page was written for the first time, which is
    when the front page starts linking to it.
    """
    names = await metrics.saved()
    if not names:
        return False
    metrics_dir = paths.get_catalog_site_dir() / _METRICS_PAGE_PATH
    for name in names:
        await _write(metrics_dir / name, await metrics.read(name))
    # The names are dates, oldest first
    latest = await metrics.read(names[-1])
    await _write(metrics_dir / "metrics.json", latest)
    # A result saved by another version of the report can't be read into this one's
    # models. The pages already there are left until the next report replaces them.
    if json.loads(latest).get("schema_version") != metrics.SCHEMA_VERSION:
        log.info(f"Catalog site: metrics report {names[-1]} is of another version, pages not rewritten")
        return False
    report = metrics.Report.model_validate_json(latest)
    is_first = not await aiofiles.os.path.exists((metrics_dir / "index.html").path)
    for template, page in (
        (_ENVIRONMENT.get_template("metrics.html"), "index.html"),
        (_ENVIRONMENT.get_template("metrics_detail.html"), "detail.html"),
    ):
        await _write(metrics_dir / page, _render(template, report=report, root="../"))
    return is_first


async def queue_committee_regeneration(data: db.Session, asf_uid: str, committee_key: str) -> sql.Task:
    """Queue a rebuild of one committee's pages and its projects', reusing one already queued.

    Adds the task to the caller's session without committing.
    """
    existing = await _queued_regeneration(data, committee_key)
    if existing is not None:
        return existing
    task = sql.Task(
        status=sql.TaskStatus.QUEUED,
        task_type=sql.TaskType.CATALOG_SITE_GENERATE,
        task_args=args.CatalogSiteGenerate(asf_uid=asf_uid, committee_key=committee_key).model_dump(),
        asf_uid=asf_uid,
        project_key=None,
    )
    data.add(task)
    return task


async def queue_full_regeneration(data: db.Session, asf_uid: str) -> sql.Task:
    """Queue a full rebuild of the whole catalog site, reusing one already queued."""
    existing = await _queued_regeneration(data, None)
    if existing is not None:
        return existing
    task = sql.Task(
        status=sql.TaskStatus.QUEUED,
        task_type=sql.TaskType.CATALOG_SITE_GENERATE,
        task_args=args.CatalogSiteGenerate(asf_uid=asf_uid, project_key=None).model_dump(),
        asf_uid=asf_uid,
        project_key=None,
    )
    data.add(task)
    return task


async def queue_regeneration(data: db.Session, asf_uid: str, project_key: str) -> None:
    """Queue an incremental regeneration of one project's subtree.

    Adds the task to the caller's session without committing, so it sits in the
    same transaction as the catalogue change that triggered it. A QUEUED task
    already waiting for the same project is left to do the work, since it will
    read the committed change anyway; a run that's already in flight is serialized
    separately, by the handler deferring to it.
    """
    existing = await data.task(
        status=sql.TaskStatus.QUEUED,
        task_type=sql.TaskType.CATALOG_SITE_GENERATE,
        project_key=project_key,
    ).get()
    if existing is not None:
        return
    data.add(
        sql.Task(
            status=sql.TaskStatus.QUEUED,
            task_type=sql.TaskType.CATALOG_SITE_GENERATE,
            task_args=args.CatalogSiteGenerate(asf_uid=asf_uid, project_key=project_key).model_dump(),
            asf_uid=asf_uid,
            project_key=project_key,
        )
    )


async def regenerate_committee(data: db.Session, committee_key: str) -> None:
    """Rewrite one committee's pages and those of all its projects."""
    # The indexes and the summary feeds are built from every committee
    committees = await data.committee(_projects=True).all()
    committee = next((c for c in committees if c.key == committee_key), None)
    if committee is None:
        log.warning(f"Catalog site: committee {committee_key} not found, skipping regeneration")
        return
    site_dir = paths.get_catalog_site_dir()
    await _write_assets(site_dir)
    # Of the per-project files, only this committee's can have changed
    only = {project.key for project in committee.projects}
    await _guarded_write("release summary feeds", _write_project_releases(data, committees, site_dir, only=only))
    await _write_committee_pages(data, [committee], site_dir)
    await _write_index_pages(data, site_dir, committees)


async def regenerate_indexes(data: db.Session) -> None:
    """Rewrite the front page and the other pages that index the committees."""
    committees = await data.committee(_projects=True).all()
    await _write_index_pages(data, paths.get_catalog_site_dir(), committees)


async def regenerate_project(data: db.Session, project_key: str) -> None:
    """Rewrite one project's pages and refresh its committee index."""
    project = await data.project(key=project_key, _committee=True).get()
    if project is None:
        log.warning(f"Catalog site: project {project_key} not found, skipping regeneration")
        return
    if project.committee_key is None:
        log.warning(f"Catalog site: project {project_key} has no committee, skipping regeneration")
        return
    # The committee index is built from its projects, and the project page links back
    # past a committee that holds only the one, so both need them loaded.
    committees = await data.committee(_projects=True).all()
    committee = next((c for c in committees if c.key == project.committee_key), None)
    if committee is None:
        log.warning(f"Catalog site: committee {project.committee_key} not found, skipping regeneration")
        return
    site_dir = paths.get_catalog_site_dir()
    await _write_assets(site_dir)
    collected: dict[str, Sequence[sql.Release]] = {}
    await _write_committee_index(data, committee, site_dir, collected)
    # A project sharing its committee's key is the committee page, so it's written already
    if project.key != committee.key:
        collected[project.key] = await _write_project(data, committee, project, site_dir)
    # A first release, or a last one archived, moves a committee on or off the front page
    # and between the Incubator's two columns, so the indexes are rebuilt every time too.
    await _write_index_pages(data, site_dir, committees)
    # The summary feed reflects the catalogue as a whole, so a change to any one project
    # refreshes it, the same as it refreshes the front page. Of the per-project files, only
    # this project's can have changed.
    await _guarded_write(
        "release summary feeds", _write_project_releases(data, committees, site_dir, only={project.key})
    )
    await _guarded_write(
        f"{committee.key} activity log", _write_committee_activity(data, committee, site_dir, collected)
    )


def _activity_document(
    committee: sql.Committee,
    releases: Iterable[sql.Release],
    now: datetime.datetime,
    *,
    managed_releases: AbstractSet[tuple[str, str]] | None = None,
    vote_durations: Mapping[tuple[str, str], int] | None = None,
    ballots: Mapping[str, Sequence[sql.BallotPaper]] | None = None,
    cap_approvals: Sequence[sql.ApprovalRequest] | None = None,
) -> dict[str, Any]:
    """One committee's activity: its releases, and its archivals within the window.

    The releases are every current release, plus any archived one released within the window.
    Both lists run newest first, dated on the release or the archival as the case may be.
    An undated release sits at the end of its list.
    """
    since = now - _ACTIVITY_ARCHIVAL_WINDOW
    current: list[tuple[datetime.datetime | None, dict[str, Any]]] = []
    archived: list[tuple[datetime.datetime | None, dict[str, Any]]] = []
    for release in releases:
        if release.phase != sql.ReleasePhase.RELEASE:
            continue
        # An archived release still counts as released if that happened inside the window
        released_recently = (release.released is not None) and (release.released >= since)
        if (not release.is_archived) or released_recently:
            key = (release.project_key, release.version)
            event = _activity_release(
                release,
                managed=managed_releases is not None and key in managed_releases,
                duration=vote_durations.get(key) if vote_durations is not None else None,
                ballots=ballots.get(release.key) if ballots is not None else None,
            )
            current.append((release.released, event))
        if release.is_archived and (release.archived is not None) and (release.archived >= since):
            archived.append((release.archived, _activity_event(release, release.archived)))
    policies = []
    if committee.vote_mode is not None:
        action = interaction.committee_vote_mode_action(committee)
        if action != sql.ApprovalAction.EMAIL_VOTING:
            approval = max(
                (
                    request
                    for request in cap_approvals or ()
                    if request.project_key is None
                    and request.status == sql.ApprovalStatus.COMPLETED
                    and request.action == action
                ),
                key=lambda request: (request.resolved_at or request.requested_at, request.id or 0),
                default=None,
            )
            if approval is not None:
                policy = {"action": approval.action.value}
                if (approved := _date_only(approval.resolved_at)) is not None:
                    policy["approved"] = approved
                if approval.permalink:
                    policy["permalink"] = approval.permalink
                policies.append(policy)
    return {
        "pmc": committee.key,
        "name": committee.display_name,
        "generated": _date_only(now),
        "archived_since": _date_only(since),
        "releases": _activity_newest_first(current),
        "archivals": _activity_newest_first(archived),
        "cap_policies": policies,
    }


def _activity_event(release: sql.Release, when: datetime.datetime | None) -> dict[str, Any]:
    event = {"project": release.project_key, "version": release.version}
    if (date := _date_only(when)) is not None:
        event = {"date": date, **event}
    return event


def _activity_newest_first(events: list[tuple[datetime.datetime | None, dict[str, Any]]]) -> list[dict[str, Any]]:
    # The log shows the day, so the order is by day too; events on the same day read in
    # project and version order
    events.sort(key=lambda item: (item[1]["project"], item[1]["version"]))
    events.sort(key=lambda item: (item[0] or _EPOCH).date(), reverse=True)
    return [event for _, event in events]


def _activity_release(
    release: sql.Release, *, managed: bool, duration: int | None, ballots: Sequence[sql.BallotPaper] | None
) -> dict[str, Any]:
    event = _activity_event(release, release.released)
    started, resolved = release.vote_started, release.vote_resolved
    via_atr = managed or (
        started is not None and release.released is not None and started.date() <= release.released.date()
    )
    event["via_atr"] = via_atr
    if release.vote_thread_url:
        event["vote_thread_url"] = release.vote_thread_url
    if release.expedited:
        return event

    if via_atr:
        if duration is not None:
            event["configured_duration_hours"] = duration
        if started is not None and resolved is not None and resolved >= started:
            event["actual_duration_hours"] = round((resolved - started).total_seconds() / 3600, 1)
        if release.vote_early_reason:
            event["early_reason"] = release.vote_early_reason
        if release.vote_mode == sql.VoteMode.TRUSTED and release.current_vote_seq is not None and ballots is not None:
            counts = collections.Counter(ballot.choice for ballot in ballots if ballot.is_binding_at_cast)
            event["binding_votes"] = {
                "yes": counts[sql.VoteChoice.YES],
                "no": counts[sql.VoteChoice.NO],
                "abstain": counts[sql.VoteChoice.ABSTAIN],
            }
    return event


def _artifact_classifier_combos(
    version: api.CatalogVersion, pmc: str, project: str
) -> Iterator[tuple[dict[str, str], str]]:
    """(minimal unique classifier combo, download URL) per downloadable artifact.

    A file's classifiers are class/os/arch/ext; the combo is the smallest subset no other file in
    the release shares, so `?<combo>` names it and no fewer qualifiers would. A file whose whole
    classifier set another file also has - or which carries no classifiers - yields nothing;
    file_name and subpath still address it. Larger combos come first, so an over-specified query
    matches the most specific rule.
    """
    strip = {"apache", pmc, project}
    release_version = str(version.version)
    classified: list[tuple[dict[str, str], str]] = []
    for artifact in version.artifacts:
        url = artifact.artifact_url
        if url is None:
            continue
        classifiers = _artifact_classifiers(artifact, release_version, strip)
        if classifiers:
            classified.append((classifiers, url))
    combos: list[tuple[dict[str, str], str]] = []
    for index, (classifiers, url) in enumerate(classified):
        others = [other for i, (other, _) in enumerate(classified) if i != index]
        combo = _minimal_combo(classifiers, others)
        if combo is not None:
            combos.append((combo, url))
    combos.sort(key=lambda combo_url: len(combo_url[0]), reverse=True)
    yield from combos


def _artifact_classifiers(artifact: api.CatalogArtifact, version: str, strip: Iterable[str]) -> dict[str, str]:
    """The classifier qualifiers a downloadable artifact carries: class, os, arch, ext.

    `class` is the stored classification mapped to its short token; `os`/`arch` are read from
    the subpath tail and `ext` from the file name, all canonicalised by classify.
    """
    classifiers: dict[str, str] = {}
    if artifact.classification is not None:
        class_token = _CLASS_QUALIFIER.get(artifact.classification)
        if class_token is not None:
            classifiers["class"] = class_token
    tail = _artifact_subpath(artifact.artifact_path, version, strip)
    if (os_value := classify.os_in(tail)) is not None:
        classifiers["os"] = os_value
    if (arch_value := classify.arch_in(tail)) is not None:
        classifiers["arch"] = arch_value
    if (ext_value := classify.ext_of(artifact.artifact_path)) is not None:
        classifiers["ext"] = ext_value
    return classifiers


def _artifact_downloads(artifact: api.CatalogArtifact) -> Iterator[tuple[str, str]]:
    """(file name, download URL) per file an artifact exposes: itself, signature, checksum, SBOM.

    A pair with no URL - not downloadable, or the companion absent - is skipped.
    """
    pairs = (
        (artifact.artifact_path, artifact.artifact_url),
        (artifact.signature_path, artifact.signature_url),
        (artifact.checksum_path, artifact.checksum_url),
        (artifact.sbom_path, artifact.sbom_url),
    )
    for file_name, url in pairs:
        if (file_name is not None) and (url is not None):
            yield file_name, url


def _artifact_subpath(file_name: str, version: str, strip: Iterable[str]) -> str:
    """An artifact's distinguishing tail, for the `subpath` qualifier.

    The part after the release version when the file name carries it
    (apache-ivy-2.0.0-bin-with-deps.tar.gz -> bin-with-deps.tar.gz); otherwise the file name
    with `strip` (apache, the PMC and project names) removed longest-first
    (apache-airflow-providers-amazon-1.0.0-bin.tar.gz -> amazon-1.0.0-bin.tar.gz).
    """
    index = file_name.find(version)
    if index != -1:
        return file_name[index + len(version) :].lstrip("-+._")
    trimmed = file_name
    for token in sorted(strip, key=len, reverse=True):
        if token:
            trimmed = re.sub(re.escape(token), "", trimmed, flags=re.IGNORECASE)
    return trimmed.lstrip("-+._")


def _artifact_subpaths(version: api.CatalogVersion, pmc: str, project: str) -> Iterator[tuple[str, str]]:
    """(subpath, download URL) per downloadable artifact, skipping empty or colliding tails.

    A tail two artifacts share can't name one file, so it's dropped; file_name still covers them.
    """
    release_version = str(version.version)
    strip = {"apache", pmc, project}
    derived: list[tuple[str, str]] = []
    for artifact in version.artifacts:
        url = artifact.artifact_url
        if url is None:
            continue
        derived.append((_artifact_subpath(artifact.artifact_path, release_version, strip), url))
    yield from _unique(derived)


async def _attic_committee_entry(data: db.Session, committee: sql.Committee) -> _AtticEntry:
    # The committee's own-named project is its TLP, the rest are its subprojects. With no TLP
    # the entry opens at the committee page instead
    members = sorted(committee.projects, key=lambda project: project.display_name.lower())
    tlp = next((project for project in members if project.key == committee.key), None)
    own = await _attic_project(data, tlp) if tlp is not None else None
    subprojects = [await _attic_project(data, project) for project in members if project is not tlp]
    counted = [own, *subprojects] if own is not None else subprojects
    return _AtticEntry(
        name=committee.display_name,
        href=own.href if own is not None else f"../{committee.key}/index.html",
        retired=committee.archived,
        release_count=sum(project.release_count for project in counted),
        last_date=max((project.last_date for project in counted if project.last_date is not None), default=None),
        subprojects=subprojects,
    )


async def _attic_entries(
    data: db.Session, projects: Sequence[sql.Project], committees: Sequence[sql.Committee]
) -> list[_AtticEntry]:
    # A dissolved PMC's projects are filed either under the Attic itself or under a committee
    # that kept its own key. The Attic's own projects have no committee date, so they're entries on their own
    entries: list[_AtticEntry] = []
    for project in projects:
        own = await _attic_project(data, project)
        entries.append(
            _AtticEntry(
                name=own.name,
                href=own.href,
                retired=None,
                release_count=own.release_count,
                last_date=own.last_date,
                subprojects=[],
            )
        )
    for committee in committees:
        entries.append(await _attic_committee_entry(data, committee))
    entries.sort(key=lambda entry: entry.name.lower())
    return entries


async def _attic_project(data: db.Session, project: sql.Project) -> _AtticProject:
    # Current and archived releases both count - a retired project can still hold one that was
    # never archived itself
    summary = await _subproject_summary(data, project)
    dates = [date for date in (summary.latest_date, summary.last_archived_date) if date is not None]
    return _AtticProject(
        name=project.display_name,
        href=f"../{project.key}/archive.html",
        release_count=summary.release_count + summary.archived_count,
        last_date=max(dates, default=None),
    )


def _categories(commas: str | None) -> list[str]:
    # Placeholder tokens are dropped along the way
    return [token for token in _comma_list(commas) if token not in _JUNK_CATEGORIES]


def _comma_list(commas: str | None) -> list[str]:
    # ATR stores these comma-separated, sometimes with a space and sometimes without; the
    # feed carries them as lists
    return [token.strip() for token in (commas or "").split(",") if token.strip()]


async def _committee_summaries(data: db.Session, committees: Sequence[sql.Committee]) -> dict[str, _CommitteeSummary]:
    """Fold the released artifacts onto the committee card that shows them on the front page."""
    releases = await data.release(phase=sql.ReleasePhase.RELEASE, _committee=True, _project=True).all()
    counts: dict[str, int] = {}
    archived_counts: dict[str, int] = {}
    latest: dict[str, datetime.datetime] = {}
    for release in releases:
        committee = release.project.committee
        if committee is None:
            continue
        key = _INCUBATOR_COMMITTEE_KEY if committee.is_podling else committee.key
        if release.is_archived:
            archived_counts[key] = archived_counts.get(key, 0) + 1
            continue
        counts[key] = counts.get(key, 0) + 1
        released = release.released
        if (released is not None) and ((key not in latest) or (released > latest[key])):
            latest[key] = released
    # The search matches project names as well as committee names, so each card lists its
    # projects, ready to link straight to whichever ones a search hits. The Incubator lists
    # its podlings, which are committees rather than projects.
    links: dict[str, list[_ProjectLink]] = {
        committee.key: sorted(
            _ProjectLink(name=project.display_name, target=f"{project.key}/index.html")
            for project in committee.projects
        )
        for committee in committees
    }
    links[_INCUBATOR_COMMITTEE_KEY] = sorted(
        _ProjectLink(name=committee.display_name, target=_podling_target(committee))
        for committee in committees
        if committee.is_podling
    )
    return {
        key: _CommitteeSummary(
            release_count=counts.get(key, 0),
            archived_count=archived_counts.get(key, 0),
            latest_date=latest.get(key),
            projects=links.get(key, []),
        )
        for key in (set(counts) | set(archived_counts) | set(links))
    }


def _counted(count: int, noun: str) -> str:
    # The index cards' line under the title, e.g. "3 podlings" or "1 retired TLP"
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _date_only(when: datetime.datetime | None) -> str | None:
    # The feed dates the day, not the moment
    return when.date().isoformat() if (when is not None) else None


def _dev_list_maintainer(committee: sql.Committee, vote_address: str | None = None) -> dict[str, str]:
    # The project's own vote list is preferred, but only when it's a development
    # list on the committee's own domain - that domain is how we know it's the committee's,
    # so a private or placeholder address is never published. Otherwise the dev list by ASF
    # convention, e.g. dev@accumulo.apache.org. A dissolved PMC's projects go to the Attic,
    # but a retired podling's never went there, so it keeps its own.
    if (committee.is_archived and (not committee.is_podling)) or (committee.key == _ATTIC_COMMITTEE_KEY):
        return dict(_ATTIC_MAINTAINER)
    role = "PPMC" if committee.is_podling else "PMC"
    name = committee.name or committee.key.title()
    local, _, host = (vote_address or "").partition("@")
    if (host == committee.list_domain) and ("dev" in local.lower()):
        mbox = f"mailto:{vote_address}"
    else:
        mbox = f"mailto:dev@{committee.list_domain}"
    return {"mbox": mbox, "name": f"Apache {name} {role}"}


def _download_page(project: sql.Project, releases: Sequence[_ReleaseSummary]) -> str | None:
    """The project's download page for the feed. A page that differs by release is given for the newest release."""
    page = validation.download_page_variables_unescaped(project.download_page or "")
    if (not page) or ("{{" not in page):
        return page or None
    dated = [release for release in releases if release.date is not None]
    if not dated:
        return None
    newest = max(dated, key=lambda release: release.date or datetime.datetime.min)
    return cycles.download_page_for_version(project, newest.version)


async def _guarded_write(description: str, work: Awaitable[object]) -> None:
    """Run one index write on its own, logging and swallowing a failure so the rest proceed."""
    try:
        await work
    except Exception:
        log.exception(f"Failed to render catalog site {description}")


def _heatmap_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    return url if (parsed.scheme in {"http", "https"}) and parsed.netloc else None


async def _heatmaps(
    data: db.Session, project_key: str, releases: Sequence[sql.Release]
) -> dict[str, results.SBOMHeatmap]:
    published = {release.version for release in releases if release.phase == sql.ReleasePhase.RELEASE}
    completed = (
        await data.task(task_type=sql.TaskType.SBOM_HEATMAP, status=sql.TaskStatus.COMPLETED, project_key=project_key)
        .order_by(sql.Task.completed, sql.Task.id)
        .all()
    )
    return {
        task.version_key: task.result
        for task in completed
        if (task.version_key in published) and isinstance(task.result, results.SBOMHeatmap)
    }


def _htaccess_cond(qualifier: str, value: str) -> str:
    """A RewriteCond matching `<qualifier>=<value>` anywhere in the query string."""
    # Match the raw (percent-encoded) query string, regex-escaped so its metacharacters
    # read literally.
    encoded = re.escape(urllib.parse.quote(value, safe=""))
    return f'RewriteCond %{{QUERY_STRING}} "(^|&){qualifier}={encoded}(&|$)"'


def _htaccess_literal(url: str) -> str:
    """A URL as a RewriteRule substitution that Apache reads character for character."""
    # Bare, the %20 of an encoded space reads as backreference 2 followed by a 0
    return re.sub(r"([%$])", r"\\\1", url)


def _htaccess_rules(qualifier: str, pairs: Iterable[tuple[str, str]]) -> list[str]:
    """The RewriteCond/RewriteRule lines redirecting `?<qualifier>=<value>` per (value, URL) pair.

    Values whose URLs differ only where the value itself sits share a condition listing them
    all, and one rule that puts the matched value back as `%2`. A value counts once, with its
    first URL, since a later rule for it could never be reached.
    """
    shared: dict[tuple[str, str, int], list[str]] = {}
    alone: list[tuple[str, str]] = []
    seen: set[str] = set()
    for value, url in pairs:
        if value in seen:
            continue
        seen.add(value)
        head, found, tail = url.rpartition(urllib.parse.quote(value, safe=""))
        if found:
            shared.setdefault((head, tail, _redirect_status(url)), []).append(value)
        else:
            alone.append((value, url))

    rules: list[str] = []
    for (head, tail, status), values in shared.items():
        if len(values) == 1:
            alone.append((values[0], f"{head}{urllib.parse.quote(values[0], safe='')}{tail}"))
            continue
        target = f"{_htaccess_literal(head)}%2{_htaccess_literal(tail)}"
        for listed in _htaccess_value_lists(values):
            rules.append(f'RewriteCond %{{QUERY_STRING}} "(^|&){qualifier}=({listed})(&|$)"')
            rules.append(_redirect_rule(target, status))
    for value, url in alone:
        rules.append(_htaccess_cond(qualifier, value))
        rules.append(_redirect_rule(_htaccess_literal(url), _redirect_status(url)))
    return rules


def _htaccess_value_lists(values: Sequence[str]) -> Iterator[str]:
    """The values as regex alternations, split so no condition runs past the length limit."""
    listed: list[str] = []
    length = 0
    for value in values:
        escaped = re.escape(urllib.parse.quote(value, safe=""))
        if listed and (length + len(escaped) > _HTACCESS_VALUES_LENGTH):
            yield "|".join(listed)
            listed, length = [], 0
        listed.append(escaped)
        length += len(escaped) + 1
    if listed:
        yield "|".join(listed)


async def _lifecycle_events(data: db.Session, project: sql.Project) -> Sequence[sql.LifecycleEvent]:
    via = sql.validate_instrumented_attribute
    stmt = sqlmodel.select(sql.LifecycleEvent).where(via(sql.LifecycleEvent.project_key) == project.key)
    return (await data.execute(stmt)).scalars().all()


async def _linked_projects(data: db.Session, project_key: str) -> tuple[list[sql.Project], list[sql.Project]]:
    successors = registry.PROJECT_SUCCESSORS.items()
    earlier = [await data.project(key=old).get() for old, new in successors if new == project_key]
    later = [await data.project(key=new).get() for old, new in successors if old == project_key]
    return (
        [project for project in earlier if project and project.committee],
        [project for project in later if project and project.committee],
    )


def _minimal_combo(classifiers: dict[str, str], others: list[dict[str, str]]) -> dict[str, str] | None:
    """The smallest subset of `classifiers` that no dict in `others` contains, or None."""
    items = sorted(classifiers.items())
    for size in range(1, len(items) + 1):
        for subset in itertools.combinations(items, size):
            if not any(all(other.get(key) == value for key, value in subset) for other in others):
                return dict(subset)
    return None


def _podling_target(podling: sql.Committee) -> str:
    # Mirrors the Incubator page: a podling with a single project opens that project
    if len(podling.projects) == 1:
        return f"{podling.projects[0].key}/index.html"
    return f"{podling.key}/index.html"


def _project_feed(projects: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The project feed, without the projects that never release."""
    return {key: entry for key, entry in projects.items() if key not in _NON_RELEASING_PROJECT_KEYS}


def _project_htaccess(project_key: str, versions: Sequence[api.CatalogVersion]) -> str | None:
    """Render a project's `.htaccess`, resolving `<project>@latest`, or None if there's no release.

    The vhost maps `<project>@latest` onto `<project>/latest/`, which isn't a real directory. This
    redirects it, query string and all, into the newest release's directory, whose own `.htaccess`
    then resolves any qualifiers. Versions arrive newest first, and a current release beats an
    archived one, so a retired project's @latest still lands on its last release.
    """
    latest = next((version for version in versions if version.status == "released"), None)
    if (latest is None) and versions:
        latest = versions[0]
    # A release actually called "latest" would be shadowed, so it keeps its literal meaning
    if (latest is None) or any(str(version.version) == _LATEST_VERSION for version in versions):
        return None
    rule = f'RewriteRule "^{_LATEST_VERSION}/(.*)$" "/{project_key}/{latest.version}/$1" [R=302,NE,L]'
    return f"RewriteEngine On\n{rule}\n"


def _project_releases_entry(
    project: sql.Project,
    committee: sql.Committee,
    releases: Sequence[_ReleaseSummary],
    vote_address: str | None = None,
) -> dict[str, Any]:
    """One project's entry in the summary feed."""
    name = project.name or project.display_name
    entry: dict[str, Any] = {
        "name": name,
        "pmc": committee.key,
        "license": _ASF_LICENSE_URL,
        "maintainer": [_dev_list_maintainer(committee, vote_address)],
        "status": _project_status(project),
        "release": [_release_entry(name, release) for release in releases],
    }

    # The rest are carried over only when the project holds them, so an absent field is
    # left out rather than sent as null.
    def put(key: str, value: str | list[str] | None) -> None:
        if value:
            entry[key] = value

    put("description", project.description)
    put("shortdesc", project.short_description)
    put("homepage", project.homepage)
    put("download-page", _download_page(project, releases))
    put("bug-database", project.bug_database)
    put("mailing-list", project.mailing_lists)
    put("programming-language", _comma_list(project.programming_languages))
    put("category", _categories(project.categories))
    put("created", _date_only(project.created))
    put("repository", project.repositories)
    return entry


def _project_status(project: sql.Project) -> str:
    return project.status.value


async def _prune_directories(directory: safe.StatePath, keep: Container[str]) -> None:
    """Remove the subdirectories of one that this build didn't write.

    Files are left alone, since every page is rewritten in place. Only whole directories
    go stale, when a committee, project or release stops being catalogued under that name.
    """
    path = directory.path
    try:
        entries = await aiofiles.os.listdir(path)
    except FileNotFoundError:
        return
    pruned: list[str] = []
    for name in sorted(entries):
        if (name in keep) or (not await aiofiles.os.path.isdir(path / name)):
            continue
        await aioshutil.rmtree(path / name)
        pruned.append(name)
    if pruned:
        log.info(f"Catalog site: pruned {len(pruned)} stale directories from {path}: {', '.join(pruned)}")


async def _queued_regeneration(data: db.Session, committee_key: str | None) -> sql.Task | None:
    """The queued committee rebuild for the given key, or the queued whole-site one for None."""
    # A task row has no committee column, and both kinds leave the project unset, so they're
    # only told apart by their arguments
    queued = await data.task(
        status=sql.TaskStatus.QUEUED,
        task_type=sql.TaskType.CATALOG_SITE_GENERATE,
        project_key=None,
    ).all()
    return next((task for task in queued if task.task_args.get("committee_key") == committee_key), None)


def _redirect_rule(target: str, status: int) -> str:
    """The RewriteRule redirecting the release directory to a download URL."""
    # NE stops Apache re-encoding the already percent-encoded URL
    return f'RewriteRule "^$" "{target}" [R={status},NE,L]'


def _redirect_status(url: str) -> int:
    # archive.apache.org is a permanent home (301); the closer.lua mirror is not (302)
    return 301 if url.startswith(constants.ARCHIVE_APACHE_URL) else 302


def _release_entry(project_name: str, release: _ReleaseSummary) -> dict[str, Any]:
    # Each release repeats the project name, and carries the version under its DOAP name,
    # revision
    entry: dict[str, Any] = {"name": project_name, "revision": release.version}
    if (created := _date_only(release.date)) is not None:
        entry["created"] = created
    return entry


def _release_feeds(
    committees: Sequence[sql.Committee],
    releases_by_project: dict[str, list[_ReleaseSummary]],
    vote_addresses: dict[str, str],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """The (project, podling) feeds, each keyed by project key and sorted.

    Podlings are split into their own feed, and Tooling is left out of both, since it
    isn't a PMC. Both are sorted by key so a rebuild that changes nothing rewrites the
    same bytes.
    """
    tlp: dict[str, dict[str, Any]] = {}
    podling: dict[str, dict[str, Any]] = {}
    for committee in committees:
        if committee.key == _TOOLING_COMMITTEE_KEY:
            continue
        target = podling if committee.is_podling else tlp
        for project in committee.projects:
            target[project.key] = _project_releases_entry(
                project, committee, releases_by_project.get(project.key, []), vote_addresses.get(project.key)
            )
    return ({key: tlp[key] for key in sorted(tlp)}, {key: podling[key] for key in sorted(podling)})


def _release_htaccess(version: api.CatalogVersion, pmc: str, project: str) -> str | None:
    """Render a release's files to an Apache `.htaccess` map, or None if none are downloadable.

    The vhost routes a qualified PURL request into the release directory; these rules match its
    query string and redirect to the download URL. Every file is reachable by `?file_name=`, each
    artifact also by `?subpath=` and by the minimal combo of its class/os/arch/ext classifiers.
    """
    downloads = itertools.chain.from_iterable(_artifact_downloads(artifact) for artifact in version.artifacts)
    rules = _htaccess_rules("file_name", downloads)
    rules.extend(_htaccess_rules("subpath", _artifact_subpaths(version, pmc, project)))
    for combo, url in _artifact_classifier_combos(version, pmc, project):
        rules.extend(_htaccess_cond(key, combo[key]) for key in sorted(combo))
        rules.append(_redirect_rule(_htaccess_literal(url), _redirect_status(url)))
    if not rules:
        return None
    return "RewriteEngine On\n" + "\n".join(rules) + "\n"


async def _released_versions_by_project(data: db.Session) -> dict[str, list[_ReleaseSummary]]:
    """Every announced release, grouped by project and newest first.

    Phase RELEASE is the catalogued releases: the current ones and the archived-historical
    ones both sit there, while candidates and previews haven't been released yet. It also
    rules out the embargoed ones, which are only ever in an earlier phase.
    """
    via = sql.validate_instrumented_attribute
    stmt = sqlmodel.select(
        via(sql.Release.project_key),
        via(sql.Release.version),
        via(sql.Release.released),
        via(sql.Release.created),
    ).where(via(sql.Release.phase) == sql.ReleasePhase.RELEASE)
    grouped: dict[str, list[_ReleaseSummary]] = collections.defaultdict(list)
    for project_key, version, released, created in (await data.execute(stmt)).all():
        grouped[project_key].append(_ReleaseSummary(version=version, date=released or created))
    for summaries in grouped.values():
        summaries.sort(key=lambda summary: ((summary.date or _EPOCH), summary.version), reverse=True)
    return grouped


def _render(template: jinja2.Template, **context: Any) -> str:
    """Render a page without the templates' indentation and blank lines.

    Each line break stays as one newline, so text reads the same. No catalog page has a
    `pre` or `textarea`, where the leading space would count.
    """
    html = template.render(**context)
    return _LINE_PADDING.sub("\n", html).strip() + "\n"


async def _subproject_summaries(data: db.Session, subprojects: Sequence[sql.Project]) -> dict[str, _SubprojectSummary]:
    return {subproject.key: await _subproject_summary(data, subproject) for subproject in subprojects}


async def _subproject_summary(data: db.Session, project: sql.Project) -> _SubprojectSummary:
    # Count from the same assembled view the subproject's own page uses, so the parent
    # summary and that page can't disagree over what counts as a release. A version whose
    # release sits in a stale draft phase still counts, the way it does on that page.
    now = datetime.datetime.now(datetime.UTC)
    artifacts = await data.artifact(project_key=project.key, _release=True).all()
    project_cycles = await data.project_cycle(project_key=project.key).all()
    assembled = catalog.assemble(project.version_method, artifacts, project_cycles, now)
    current = [version for version in assembled.versions if version.status == "released"]
    archived = [version for version in assembled.versions if version.status == "archived"]
    return _SubprojectSummary(
        release_count=len(current),
        latest_date=_latest_release_date(current),
        has_archived=bool(archived),
        archived_count=len(archived),
        last_archived_date=_latest_release_date(archived),
    )


def _latest_release_date(versions: Sequence[api.CatalogVersion]) -> datetime.datetime | None:
    return max((version.released for version in versions if version.released is not None), default=None)


def _unique(pairs: list[tuple[str, str]]) -> Iterator[tuple[str, str]]:
    """Yield the pairs whose (non-empty) key is unique in the list.

    A qualifier value that more than one artifact derives can't address a single file, so it's
    dropped rather than resolving ambiguously; file_name always covers what's dropped.
    """
    counts = collections.Counter(key for key, _ in pairs)
    for key, value in pairs:
        if key and (counts[key] == 1):
            yield key, value


async def _vote_addresses_by_project(data: db.Session) -> dict[str, str]:
    """The stored vote "to" address per project, for the maintainer field.

    Only projects that have set one appear; the value is advisory and taken as a candidate,
    not published as-is - _dev_list_maintainer decides whether it's the committee's own list.
    """
    via = sql.validate_instrumented_attribute
    stmt = sqlmodel.select(via(sql.Project.key), via(sql.ReleasePolicy.recipient_defaults)).join(
        sql.ReleasePolicy, via(sql.Project.release_policy_id) == via(sql.ReleasePolicy.id)
    )
    addresses: dict[str, str] = {}
    for project_key, recipient_defaults in (await data.execute(stmt)).all():
        to = ((recipient_defaults or {}).get("vote") or {}).get("to")
        if to:
            addresses[project_key] = to
    return addresses


async def _write(path: safe.StatePath, content: str) -> None:
    await util.atomic_write_file(path.path, content)


async def _write_assets(site_dir: safe.StatePath) -> None:
    assets_root = site_dir.path / "assets"
    for rel in _ASSETS:
        destination = assets_root / rel
        await aiofiles.os.makedirs(destination.parent, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4()}.tmp")
        try:
            await asyncio.to_thread(shutil.copyfile, _STATIC_DIR / rel, temporary)
            await aiofiles.os.replace(temporary, destination)
        finally:
            await asyncio.to_thread(temporary.unlink, missing_ok=True)
    async with aiofiles.open(_STATIC_DIR / _ICON_STYLESHEET, encoding="utf-8") as f:
        icons = await f.read()
    await _write(site_dir / "assets" / _ICON_STYLESHEET, icons.replace(_ICON_FONTS_IN_APP, _ICON_FONTS_IN_SITE))


async def _write_attic_index(
    data: db.Session,
    site_dir: safe.StatePath,
    attic: sql.Committee,
    projects: Sequence[sql.Project],
    committees: Sequence[sql.Committee],
) -> None:
    entries = await _attic_entries(data, projects, committees)
    html = _render(_ENVIRONMENT.get_template("attic.html"), committee=attic, entries=entries, root="../")
    await _write(site_dir / attic.key / "index.html", html)


async def _write_committee_activity(
    data: db.Session,
    committee: sql.Committee,
    site_dir: safe.StatePath,
    collected: Mapping[str, Sequence[sql.Release]],
) -> None:
    """Write the committee's activity log in both formats, from the same document.

    The page walk has already loaded each project's releases; only a project it didn't
    reach is fetched here.
    """
    releases: list[sql.Release] = []
    for project in committee.projects:
        loaded = collected.get(project.key)
        if loaded is None:
            loaded = await data.release(project_key=project.key, _project=False, _committee=False).all()
        releases.extend(loaded)

    via = sql.validate_instrumented_attribute
    project_keys = {release.project_key for release in releases if release.phase == sql.ReleasePhase.RELEASE}
    managed_releases: set[tuple[str, str]] = set()
    vote_durations: dict[tuple[str, str], int] = {}
    if project_keys:
        artifacts = (
            sqlmodel.select(via(sql.Artifact.project_key), via(sql.Artifact.version))
            .where(via(sql.Artifact.managed).is_(True), via(sql.Artifact.project_key).in_(project_keys))
            .distinct()
        )
        managed_releases = {(project, version) for project, version in (await data.execute(artifacts)).all()}
        tasks = (
            sqlmodel.select(via(sql.Task.project_key), via(sql.Task.version_key), via(sql.Task.task_args))
            .where(via(sql.Task.task_type) == sql.TaskType.VOTE_INITIATE, via(sql.Task.project_key).in_(project_keys))
            .order_by(via(sql.Task.added))
        )
        for project_key, version, task_args in (await data.execute(tasks)).all():
            duration = task_args.get("vote_duration") if isinstance(task_args, dict) else None
            if isinstance(duration, int) and not isinstance(duration, bool):
                vote_durations[project_key, version] = duration

    trusted_releases = [
        release
        for release in releases
        if release.phase == sql.ReleasePhase.RELEASE
        and not release.expedited
        and release.vote_mode == sql.VoteMode.TRUSTED
        and release.current_vote_seq is not None
    ]
    ballots = await interaction.published_ballots(data, trusted_releases)
    approvals = await data.approval_request(committee_key=committee.key, status=sql.ApprovalStatus.COMPLETED).all()
    document = _activity_document(
        committee,
        releases,
        datetime.datetime.now(datetime.UTC),
        managed_releases=managed_releases,
        vote_durations=vote_durations,
        ballots=ballots,
        cap_approvals=[approval for approval in approvals if approval.project_key is None],
    )
    committee_dir = site_dir / committee.key
    await _write(committee_dir / f"{_ACTIVITY_FILE}.json", json.dumps(document, indent=2))
    await _write(committee_dir / f"{_ACTIVITY_FILE}.yaml", strictyaml.as_document(document, _ACTIVITY_SCHEMA).as_yaml())


async def _write_committee_index(
    data: db.Session,
    committee: sql.Committee,
    site_dir: safe.StatePath,
    collected: dict[str, Sequence[sql.Release]],
) -> list[sql.Project]:
    """Write the committee page, returning the projects that still need one of their own.

    A committee running a project of its own name has no separate page for it. That
    project's releases become the committee page, with the others listed beneath them.
    The releases loaded for that page are added to `collected`, keyed by project.
    """
    projects = sorted(committee.projects, key=lambda project: project.display_name.lower())
    tlp = next((project for project in projects if project.key == committee.key), None)
    subprojects = [project for project in projects if project is not tlp]
    current = [project for project in subprojects if project.status in _LIVE_PROJECT_STATUSES]
    archived = [project for project in subprojects if project.status not in _LIVE_PROJECT_STATUSES]
    if tlp is not None:
        collected[tlp.key] = await _write_project(data, committee, tlp, site_dir, current, archived)
        return subprojects
    # Nothing of the committee's own to show, so the page is just the way down to
    # the projects, rendered by the same template with no project against it.
    html = _render(
        _ENVIRONMENT.get_template("project.html"),
        committee=committee,
        project=None,
        subprojects=current,
        archived_subprojects=archived,
        subproject_summaries=await _subproject_summaries(data, (*current, *archived)),
        retired=committee.is_archived,
        in_attic=committee.in_attic,
        keys_url=paths.committee_keys_url(committee),
        root="../",
    )
    await _write(site_dir / committee.key / "index.html", html)
    # Its projects sit at the site root, so nothing but the page itself belongs here
    await _prune_directories(site_dir / committee.key, set())
    return subprojects


async def _write_committee_pages(
    data: db.Session, committees: Sequence[sql.Committee], site_dir: safe.StatePath
) -> list[sql.Committee]:
    """Write each committee's own page and those of its projects, returning the ones written."""
    written: list[sql.Committee] = []
    for committee in committees:
        # The releases each project page loads, kept for the committee's activity log
        collected: dict[str, Sequence[sql.Release]] = {}
        if committee.key in _INDEXING_COMMITTEE_KEYS:
            projects = list(committee.projects)
        else:
            try:
                projects = await _write_committee_index(data, committee, site_dir, collected)
            except Exception:
                log.exception(f"Failed to render catalog site committee index for {committee.key}")
                continue
        for project in projects:
            try:
                collected[project.key] = await _write_project(data, committee, project, site_dir)
            except Exception:
                log.exception(f"Failed to render catalog site for project {project.key}")
        if committee.key in _INDEXING_COMMITTEE_KEYS:
            # These skip the committee index, which is where the tidying otherwise happens
            await _prune_directories(site_dir / committee.key, set())
        else:
            await _guarded_write(
                f"{committee.key} activity log", _write_committee_activity(data, committee, site_dir, collected)
            )
        written.append(committee)
    return written


async def _write_front_page(
    data: db.Session,
    site_dir: safe.StatePath,
    all_committees: Sequence[sql.Committee],
    listed: Sequence[sql.Committee],
    captions: Mapping[str, str],
) -> None:
    # Summaries cover every committee; only the still-releasing ones are listed.
    summaries = await _committee_summaries(data, all_committees)
    for key, caption in captions.items():
        summary = summaries.get(key)
        if summary is None:
            summaries[key] = _CommitteeSummary(
                release_count=0, archived_count=0, latest_date=None, projects=[], caption=caption
            )
        else:
            summary.caption = caption
    await _write_root_index(site_dir, listed, summaries)


async def _write_htaccess(directory: safe.StatePath, htaccess: str | None) -> None:
    # .htaccess is a dotfile, which StatePath's join rejects, so go via the raw OS path. With
    # nothing to write, a previous build's rules are removed rather than left redirecting.
    path = directory.path / ".htaccess"
    if htaccess is None:
        await asyncio.to_thread(path.unlink, missing_ok=True)
        return
    await util.atomic_write_file(path, htaccess)


async def _write_incubator_index(
    site_dir: safe.StatePath,
    incubator: sql.Committee,
    current: Sequence[sql.Committee],
    retired: Sequence[sql.Committee],
) -> None:
    def by_name(committee: sql.Committee) -> str:
        return committee.display_name.lower()

    html = _render(
        _ENVIRONMENT.get_template("incubator.html"),
        committee=incubator,
        current=sorted(current, key=by_name),
        retired=sorted(retired, key=by_name),
        root="../",
    )
    await _write(site_dir / incubator.key / "index.html", html)


async def _write_index_pages(data: db.Session, site_dir: safe.StatePath, committees: Sequence[sql.Committee]) -> None:
    """Write the three pages that index the others: the front page, Incubator and Attic."""
    current: list[sql.Committee] = []
    current_podlings: list[sql.Committee] = []
    retired_podlings: list[sql.Committee] = []
    retired_committees: list[sql.Committee] = []
    incubator: sql.Committee | None = None
    attic: sql.Committee | None = None
    for committee in committees:
        if committee.key == _INCUBATOR_COMMITTEE_KEY:
            incubator = committee
        elif committee.key == _ATTIC_COMMITTEE_KEY:
            attic = committee
        elif committee.is_podling:
            if not committee.is_archived:
                current_podlings.append(committee)
            elif committee.projects:
                # A podling that graduated into another project handed its projects over, so one
                # with none left didn't retire
                retired_podlings.append(committee)
        elif committee.is_archived:
            # Retirement is the committee's own flag - a new PMC with no project yet is still current
            retired_committees.append(committee)
        else:
            current.append(committee)
    # Each index is written on its own, so a failure rendering one doesn't starve the
    # others - above all the front page, which comes last and is the page most missed.
    # The committee is still listed even if its own index failed to render this pass;
    # overwrite-in-place means an earlier copy is likely still served.
    # The two index cards count what their pages list, where the other cards count releases
    captions: dict[str, str] = {}
    if incubator is not None:
        await _guarded_write(
            "Incubator index", _write_incubator_index(site_dir, incubator, current_podlings, retired_podlings)
        )
        current.append(incubator)
        captions[incubator.key] = _counted(len(current_podlings), "podling")
    if attic is not None:
        attic_index = _write_attic_index(data, site_dir, attic, list(attic.projects), retired_committees)
        await _guarded_write("Attic index", attic_index)
        current.append(attic)
        captions[attic.key] = _counted(len(attic.projects) + len(retired_committees), "retired TLP")
    # A dissolved committee keeps its pages, but drops off the front page, so the index
    # stays a list of where releases are still coming from.
    await _guarded_write("front page", _write_front_page(data, site_dir, committees, current, captions))


async def _write_project(
    data: db.Session,
    committee: sql.Committee,
    project: sql.Project,
    site_dir: safe.StatePath,
    subprojects: Sequence[sql.Project] = (),
    archived_subprojects: Sequence[sql.Project] = (),
) -> Sequence[sql.Release]:
    """Write the project's pages, returning the releases loaded for them."""
    now = datetime.datetime.now(datetime.UTC)
    artifacts = await data.artifact(project_key=project.key, _release=True).all()
    project_cycles = await data.project_cycle(project_key=project.key).all()
    distributions = await data.distribution(project_key=project.key).all()
    # Counted as the page is built, so a change to the project's ignores shows at the next rebuild
    async with storage.read_as_general_public(None) as ragp:
        check_totals = await ragp.checks.published_totals(catalog.checked_releases(artifacts))
    ballots = await interaction.published_ballots(data, catalog.voted_releases(artifacts))
    assembled = catalog.assemble(
        project.version_method,
        artifacts,
        project_cycles,
        now,
        distributions=distributions,
        check_totals=check_totals,
        ballots=ballots,
    )
    current = [v for v in assembled.versions if v.status == "released"]
    archived = [v for v in assembled.versions if v.status == "archived"]
    current_groups = catalog.cycle_groups(current, project_cycles, now) if assembled.grouped else []
    archived_groups = catalog.cycle_groups(archived, project_cycles, now) if assembled.grouped else []

    # Every project is addressable as <key>/<version>/artifacts.json from the site root,
    # so a purl resolves without knowing the committee. A project sharing its committee's
    # key lands on the committee directory, which is how the two share a page.
    project_dir = site_dir / project.key
    root = "../"
    retired = project.status not in _LIVE_PROJECT_STATUSES
    # The signing keys are published per committee, beside the release files themselves
    keys_url = paths.committee_keys_url(committee)
    subproject_summaries = await _subproject_summaries(data, (*subprojects, *archived_subprojects))
    earlier_projects, later_projects = await _linked_projects(data, project.key)
    # Both the project document and the per-release ones are cut from the same rows
    releases = await data.release(project_key=project.key).all()
    events = await _lifecycle_events(data, project)
    project_document = cle.project_document(project, events, releases, now=now)
    release_documents = cle.release_documents(project, releases, events, now=now)
    await _write(project_dir / "cle.json", json.dumps(project_document, indent=2, default=str))
    await _write(
        project_dir / "index.html",
        _render(
            _ENVIRONMENT.get_template("project.html"),
            committee=committee,
            project=project,
            subprojects=subprojects,
            archived_subprojects=archived_subprojects,
            subproject_summaries=subproject_summaries,
            versions=current,
            groups=current_groups,
            has_archive=bool(archived),
            retired=retired,
            # A project its PMC archived stays with the PMC, so the way back depends on
            # whether the committee's projects are in the Attic, not on the project
            in_attic=committee.in_attic,
            keys_url=keys_url,
            earlier_projects=earlier_projects,
            later_projects=later_projects,
            root=root,
        ),
    )
    await _write(
        project_dir / "archive.html",
        _render(
            _ENVIRONMENT.get_template("project_archive.html"),
            committee=committee,
            project=project,
            versions=archived,
            groups=archived_groups,
            retired=retired,
            in_attic=committee.in_attic,
            keys_url=keys_url,
            earlier_projects=earlier_projects,
            later_projects=later_projects,
            root=root,
        ),
    )
    heatmaps = await _heatmaps(data, project.key, releases)
    for version in assembled.versions:
        document = release_documents.get(str(version.version))
        snapshot = applicable_heatmap(heatmaps.get(str(version.version)), version)
        await _write_release(project_dir, committee, project, version, f"{root}../", document, snapshot)
    await _write_htaccess(project_dir, _project_htaccess(project.key, assembled.versions))
    await _prune_directories(project_dir, {str(version.version) for version in assembled.versions})
    return releases


async def _write_project_releases(
    data: db.Session, committees: Sequence[sql.Committee], site_dir: safe.StatePath, only: Container[str] | None = None
) -> None:
    """Write the two site-wide summary feeds, and each project's own file.

    The feeds are projects, and podlings on their own. Given project keys in `only`, just those
    projects' own files are rewritten; otherwise they all are.
    """
    releases_by_project = await _released_versions_by_project(data)
    vote_addresses = await _vote_addresses_by_project(data)
    projects, podlings = _release_feeds(committees, releases_by_project, vote_addresses)
    await _write(site_dir / _PROJECT_RELEASES_FILE, json.dumps(_project_feed(projects), indent=2, default=str))
    await _write(site_dir / _PODLING_RELEASES_FILE, json.dumps(podlings, indent=2, default=str))
    for key, entry in (projects | podlings).items():
        if (only is None) or (key in only):
            await _write(site_dir / key / _PROJECT_DOCUMENT_FILE, json.dumps(entry, indent=2, default=str))


async def _write_purl_landing(site_dir: safe.StatePath) -> None:
    """Write the PURL explainer, served at /purl."""
    html = _render(_ENVIRONMENT.get_template("purl.html"), root="../")
    await _write(site_dir / _PURL_PAGE_PATH / "index.html", html)


async def _write_release(
    project_dir: safe.StatePath,
    committee: sql.Committee,
    project: sql.Project,
    version: api.CatalogVersion,
    root: str,
    cle_document: dict[str, Any] | None,
    heatmap: results.SBOMHeatmap | None = None,
) -> None:
    release_dir = project_dir / str(version.version)
    if cle_document is not None:
        await _write(release_dir / "cle.json", json.dumps(cle_document, indent=2, default=str))
        # The document is a sibling of artifacts.json, so the link is relative like the page's
        version = version.model_copy(update={"cle_url": "cle.json"})
    if heatmap is not None:
        # Read only by the heatmap pages' scripts, so it is written without indentation
        await _write(release_dir / "heatmap.json", heatmap.model_dump_json())
        for template, filename in (
            (_ENVIRONMENT.get_template("heatmap.html"), "heatmap.html"),
            (_ENVIRONMENT.get_template("heatmap_city.html"), "heatmap-3d.html"),
        ):
            html = _render(
                template,
                committee=committee,
                project=project,
                release_version=version,
                root=root,
                heatmap=heatmap,
                web_url=_heatmap_url,
            )
            await _write(release_dir / filename, html)
    await _write(
        release_dir / "index.html",
        _render(
            _ENVIRONMENT.get_template("release.html"),
            committee=committee,
            project=project,
            release_version=version,
            root=root,
            heatmap=heatmap,
        ),
    )
    await _write(release_dir / "artifacts.json", version.model_dump_json(indent=2))
    await _write_htaccess(release_dir, _release_htaccess(version, committee.key, project.key))
    if heatmap is None:
        for name in ("heatmap.html", "heatmap.json", "heatmap-3d.html"):
            await asyncio.to_thread((release_dir / name).path.unlink, missing_ok=True)


async def _write_root_index(
    site_dir: safe.StatePath, committees: Sequence[sql.Committee], summaries: dict[str, _CommitteeSummary]
) -> None:
    ordered = sorted(committees, key=lambda committee: committee.display_name.lower())
    # The metrics page isn't there until the first report is published, so it's only
    # linked once it is
    has_metrics = await aiofiles.os.path.exists((site_dir / _METRICS_PAGE_PATH / "index.html").path)
    await _write(
        site_dir / "index.html",
        _render(
            _ENVIRONMENT.get_template("index.html"),
            committees=ordered,
            summaries=summaries,
            root="",
            has_metrics=has_metrics,
        ),
    )
