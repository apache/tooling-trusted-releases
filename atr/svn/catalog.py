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
Catalogue published dist commits into the database via the storage interface.
"""

import dataclasses
import datetime
import pathlib
from collections.abc import Sequence
from typing import Final, NamedTuple

import sqlalchemy

import atr.analysis as analysis
import atr.classify as classify
import atr.config as config
import atr.constants as constants
import atr.db as db
import atr.log as log
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage as storage
import atr.storage.writers.release as release
import atr.svn as svn
import atr.svn.dist as dist
import atr.svn.dist_rules as dist_rules

# We only watch published releases; dev candidate activity is out of scope
_RELEASE_PREFIX: Final[str] = dist.RELEASE_PREFIX

# Companion files paired to an artifact by basename, strongest first
SIGNATURE_SUFFIXES: Final[tuple[str, ...]] = (".asc", ".sig")
CHECKSUM_SUFFIXES: Final[tuple[str, ...]] = (".sha512", ".sha256", ".sha1", ".sha", ".mds", ".md5")

type _ResolvedArchive = tuple[safe.ProjectKey, safe.VersionKey]
# A release a removal retires, with its release key
type _RetiredRelease = tuple[safe.ProjectKey, safe.VersionKey, str]

# How a release is identified while a commit is being read: committee, subproject, version, with
# the version lowercased so files that spell it differently land in one release
type _ReleaseKey = tuple[str, str | None, str]


class ResolvedRelease(NamedTuple):
    # A release resolved against ATR's projects: the project, version and artifacts to catalogue
    # it with
    project_key: safe.ProjectKey
    version_key: safe.VersionKey
    artifacts: list[release.ArtifactInput]


class _SupersededDraft(NamedTuple):
    # An in-progress draft ATR still holds for a version now seen published outside
    # ATR. The draft is wiped and, where we know who was working on it, its author
    # told, before the published release is catalogued over the top
    project_key: safe.ProjectKey
    version_key: safe.VersionKey
    author_asf_uid: str | None


class _DistFile(NamedTuple):
    # An artifact file of a release, as its directory under the release root and its name
    dirpath: str
    name: str
    is_source: bool


class _ReleaseResolution(NamedTuple):
    # What resolving one added release comes to: the release to catalogue when it's
    # new to ATR, any draft it supersedes that has to be wiped first, and the release itself
    # when no project could be found for it, to hold for review
    catalogue: ResolvedRelease | None
    supersede: _SupersededDraft | None
    hold: _ReleaseFiles | None = None
    extend: ResolvedRelease | None = None
    is_new: bool = False


@dataclasses.dataclass
class _ReleaseFiles:
    # Added files for one release in a commit as (dir-under-release, basename, classification),
    # so artifacts pair with companions in the same directory and each file is classified once.
    # The version is as the first file seen writes it (3.0.0-M3), not the lowercased key
    committee: str
    subproject: str | None
    version: str
    files: list[tuple[str, str, classify.FileType]] = dataclasses.field(default_factory=list)
    has_source: bool = False


class _StructuralChanges(NamedTuple):
    # Releases whose files the commit lists, version directories it deleted (as their path under
    # the release root), artifact files it deleted on their own (as download-path-suffix and file
    # name), and version directories it added whole, mapped to their path under the release root.
    # Both kinds of deletion are looked up in the artifacts table. Releases held for review also
    # need every directory the commit deleted, version or not, and the added files that came with
    # no source
    added: dict[_ReleaseKey, _ReleaseFiles]
    removed_dirs: set[str]
    removed_files: list[tuple[str, str]]
    copied: dict[_ReleaseKey, str]
    deleted_dirs: set[str]
    without_source: list[_ReleaseFiles]


async def catalogue_commit(commit: dict) -> None:
    if str(commit.get("committer", "")) == svn.ASF_TOOL:
        return
    changed = commit.get("changed", {})
    if not isinstance(changed, dict):
        log.warning(f"dist commit payload has unexpected changed shape: {type(changed).__name__}")
        return
    # Load the decomposer's tunables once, so this whole commit is read against one
    # consistent rule set even if an admin edits the table mid-flight
    async with db.session() as data:
        rules = await dist_rules.load(data)
    changes = _structural_changes(rules, changed)
    added, removed_dirs = changes.added, changes.removed_dirs
    without_source = changes.without_source + await _expand_copied(rules, changes.copied, added)
    added = _collapse_airflow_providers(rules, added)
    # Files with no source only matter where a release is waiting for them, which is asked before
    # the commit costs a read of its revision properties. A commit that deletes a
    # directory is always read further, version directory or not, since a waiting release may
    # have sat under it
    joinable = await _joinable(without_source)
    if not (added or changes.deleted_dirs or changes.removed_files or joinable):
        return
    if await _committed_by_atr(commit.get("id")):
        return
    date = _commit_date(commit)
    revision = _revision(commit)
    committer = _committer(commit)
    # Resolve against ATR's projects in a read session first, so decomposition and
    # project lookups stay out of the storage writer
    async with db.session() as data:
        releases, supersessions, archives, held, extensions = await _resolve_changes(
            rules, data, added, removed_dirs, changes.removed_files, revision
        )
    # Report mode (the default) just logs the cataloguing it would do; active mode hands
    # the resolved work to the system actor. The releases list is told either way, since
    # that only depends on having seen the release, not on having recorded it
    async with storage.write_as_system(storage.WriteAsDistCatalogService) as wadcs:
        if config.get().DIST_CATALOG_WRITE:
            seen, retired = await _apply_changes(wadcs, releases, supersessions, archives, date, revision, committer)
            await _extend_releases(wadcs, extensions, changes, date, revision, committer)
            await _drop_catalogued_held(wadcs, rules, added)
            await _hold(wadcs, held, date, revision, committer)
            await _join_held(wadcs, joinable, revision, committer)
            await _archive_held(wadcs, changes.deleted_dirs, changes.removed_files, date, revision)
            superseded_keys = {f"{s.project_key!s}-{s.version_key!s}" for s in supersessions}
        else:
            _report(releases, supersessions, archives, extensions, date)
            for rel_files in held:
                log.info(f"dist watcher (report mode) would hold {_held_label(rel_files)} for review")
            seen, retired = releases, archives
            # Report mode wipes nothing, so its email never claims a draft was removed
            superseded_keys = set()
        await _notify(wadcs, seen, retired, date, superseded_keys)


async def catalogued_release(data: db.Session, project_key: str, version: str) -> sql.Release | None:
    # The release under any spelling of the version, since dist may write it differently from
    # the catalogue (3.0.0-M3 against an older 3.0.0-m3). Where a case split left both spellings
    # catalogued, the one asked for wins
    via = sql.validate_instrumented_attribute
    matches = await (
        data.release(project_key=project_key)
        .where(sqlalchemy.func.lower(via(sql.Release.version)) == version.lower())
        .all()
    )
    for match in matches:
        if match.version == version:
            return match
    return min(matches, key=lambda match: match.key, default=None)


def held_artifacts(
    area: str, subproject: str | None, version: str, files: list[str], commits: dict[str, dict[str, int | str]]
) -> list[release.ArtifactInput]:
    # The artifacts of a release held for review, from its stored paths, built the way a commit's
    # own files are so it's catalogued no differently once it has a project
    bundle = _held_bundle(area, subproject, version, files)
    return _with_commits(_artifacts(bundle), commits) if (bundle is not None) else []


async def resolve_held(
    rules: dist.DistRules,
    data: db.Session,
    area: str,
    subproject: str | None,
    version: str,
    files: list[str],
    commits: dict[str, dict[str, int | str]],
) -> ResolvedRelease | None:
    # Where a release held for review would be catalogued were its commit read now: the project,
    # version and artifacts, by the same resolution a commit's own releases get. None when it
    # still has no project, has no files, its version is no valid key, or the project has that
    # version as a current release or a preview
    bundle = _held_bundle(area, subproject, version, files)
    if bundle is None:
        return None
    resolved = (await _resolve_release(rules, data, bundle)).catalogue
    if resolved is None:
        return None
    return resolved._replace(artifacts=_with_commits(resolved.artifacts, commits))


async def _any_on_dist(
    files: Sequence[_DistFile], removed_dirs: set[str], removed_files: set[tuple[str, str]], revision: int | None
) -> bool:
    # Whether the commit leaves any of the files on dist. A file it leaves alone may have gone in
    # an earlier commit, and ATR keeps no record of that, so dist is asked about each
    for file in files:
        if _removed(file, removed_dirs, removed_files):
            continue
        if await _on_dist(f"{file.dirpath}/{file.name}", revision):
            return True
    return False


async def _apply_changes(
    wadcs: storage.WriteAsDistCatalogService,
    releases: list[ResolvedRelease],
    supersessions: list[_SupersededDraft],
    archives: list[_ResolvedArchive],
    date: datetime.datetime,
    revision: int | None,
    committer: str | None,
) -> tuple[list[ResolvedRelease], list[_ResolvedArchive]]:
    # An external publish overtook a draft ATR still held. Wipe the draft first, so
    # cataloguing the published release below finds a clear version rather than the
    # stale row, which catalogue_release would otherwise leave alone
    superseded_failed = await _apply_supersessions(wadcs, supersessions)
    catalogued: list[ResolvedRelease] = []
    retired: list[_ResolvedArchive] = []
    for project_key, version_key, resolved_artifacts in releases:
        if f"{project_key!s}-{version_key!s}" in superseded_failed:
            # The stale draft is still there, so cataloguing would only be skipped
            continue
        # Files listed from a copied directory came in with this commit too
        artifacts = [
            dataclasses.replace(artifact, svn_revision=revision, svn_committer=committer)
            for artifact in resolved_artifacts
        ]
        try:
            error = await wadcs.release_catalogue_release(project_key, version_key, date, artifacts)
        except Exception:
            log.exception(f"dist watcher failed to catalogue {project_key!s} {version_key!s}")
            continue
        if error is not None:
            log.warning(f"dist watcher could not catalogue {project_key!s} {version_key!s}: {error}")
            continue
        catalogued.append(ResolvedRelease(project_key, version_key, artifacts))
        try:
            await wadcs.checks_dist_queue(project_key, version_key)
        except Exception:
            log.exception(f"dist watcher failed to queue the check of {project_key!s} {version_key!s}")
    for project_key, version_key in archives:
        try:
            error = await wadcs.release_archive(project_key, version_key)
        except Exception:
            log.exception(f"dist watcher failed to archive {project_key!s} {version_key!s}")
            continue
        if error is not None:
            log.info(f"dist watcher did not archive {project_key!s} {version_key!s}: {error}")
            continue
        retired.append((project_key, version_key))
    return catalogued, retired


async def _apply_supersessions(
    wadcs: storage.WriteAsDistCatalogService,
    supersessions: list[_SupersededDraft],
) -> set[str]:
    # Wipe each draft an external publish overtook, returning the keys whose wipe failed so
    # the caller skips cataloguing over a draft that's still present
    failed: set[str] = set()
    for project_key, version_key, author_asf_uid in supersessions:
        try:
            error = await wadcs.release_supersede_draft(project_key, version_key, author_asf_uid)
        except Exception:
            log.exception(f"dist watcher failed to supersede draft {project_key!s} {version_key!s}")
            failed.add(f"{project_key!s}-{version_key!s}")
            continue
        if error is not None:
            log.warning(f"dist watcher could not supersede draft {project_key!s} {version_key!s}: {error}")
            failed.add(f"{project_key!s}-{version_key!s}")
    return failed


async def _archive_held(
    wadcs: storage.WriteAsDistCatalogService,
    deleted_dirs: set[str],
    removed_files: list[tuple[str, str]],
    date: datetime.datetime,
    revision: int | None,
) -> None:
    # A release still waiting for a project isn't in the catalogue, so its leaving dist is
    # followed here, whichever directory above its files was deleted. It keeps waiting, to be
    # filed as an archived release. A whole area going is a move, which isn't followed for
    # catalogued releases either. This runs after _hold, so a release moved within a commit is
    # found on dist at its new path
    dirs = {directory for directory in deleted_dirs if not _is_area(directory)}
    files = set(removed_files)
    if not (dirs or files):
        return
    async with db.session() as data:
        rows = await data.dist_held_release(archived=None).all()
    for row in rows:
        if (row.id is None) or not await _held_left_dist(row, dirs, files, revision):
            continue
        try:
            await wadcs.dist_held_left_dist(row.id, date)
        except Exception:
            log.exception(f"dist watcher failed to record that held release {row.id} left dist")


def _artifacts(rel_files: _ReleaseFiles) -> list[release.ArtifactInput]:
    # One input per real artifact file (source/binary/docs); companions are paired
    # from the same directory in this commit, and left null when they're not here
    by_dir: dict[str, set[str]] = {}
    for dirpath, name, _ in rel_files.files:
        by_dir.setdefault(dirpath, set()).add(name)
    artifacts: list[release.ArtifactInput] = []
    seen: set[str] = set()
    for dirpath, name, file_type in rel_files.files:
        if (name in seen) or (file_type in (classify.FileType.METADATA, classify.FileType.DISALLOWED)):
            continue
        if not analysis.is_artifact(name):
            continue
        seen.add(name)
        siblings = by_dir[dirpath]
        artifacts.append(
            release.ArtifactInput(
                artifact_path=name,
                classification=file_type.value,
                download_path_suffix=dirpath,
                signature_path=_companion(siblings, name, SIGNATURE_SUFFIXES),
                checksum_path=_companion(siblings, name, CHECKSUM_SUFFIXES),
                sbom_path=_sbom_companion(siblings, name),
            )
        )
    return artifacts


def _awaiting_announce(release_record: sql.Release, removed: str) -> bool:
    # A release ATR has published but not yet announced isn't in the catalogue, so there's nothing
    # to archive. Its files leaving where ATR put them is most likely a move by hand, which needs
    # the rows relocating before the release can be announced, so it's flagged and left alone
    if release_record.phase is sql.ReleasePhase.RELEASE:
        return False
    if release_record.phase is sql.ReleasePhase.RELEASE_PREVIEW:
        log.warning(
            f"dist watcher saw {removed} removed from dist, which ATR published for {release_record.key};"
            " the release is still waiting to be announced"
        )
    return True


async def _best_candidate(data: db.Session, projects: list[sql.Project], committee: str, version: str) -> sql.Project:
    # Several candidates can exist at once, e.g. once a subproject graduates under its bare name
    # (opendal/reqsign against the reqsign TLP). One holding this version with its files in this
    # committee's dist area owns them - holding the version alone isn't enough, as unrelated
    # projects reuse version numbers. Failing that, one from this committee, and only then key order
    ranked: list[tuple[tuple[bool, bool, int], sql.Project]] = []
    for index, project in enumerate(projects):
        holds = await _holds_in_area(data, project.key, version, committee)
        ranked.append(((not holds, project.committee_key != committee, index), project))
    return min(ranked, key=lambda entry: entry[0])[1]


def _commit_date(commit: dict) -> datetime.datetime:
    # svn dates look like "2026-06-12 15:23:41 +0000 (Fri, 12 Jun 2026)"
    head = str(commit.get("date", "")).split(" (", 1)[0]
    try:
        return datetime.datetime.strptime(head, "%Y-%m-%d %H:%M:%S %z")
    except ValueError:
        return datetime.datetime.now(datetime.UTC)


async def _committed_by_atr(revision: object) -> bool:
    # Our own publishes carry the asf:tool=atr revprop; a failed read catalogues rather than drops,
    # since a duplicate release is recoverable and a missed one isn't. We read it from the public
    # dist root rather than SVN_PUBLISH_URL, as the publish credentials are scoped to the release
    # path and can't read the repository-level revision resource that revprops live on
    if revision is None:
        return False
    try:
        return await svn.committed_by_atr(f"{constants.SVN_DIST_ROOT_URL}/{_RELEASE_PREFIX}", str(revision))
    except svn.CommandExecutionError as exc:
        reason = svn.error_message(exc)
        log.error(f"dist watcher could not read asf:tool for r{revision}; treating it as external: {reason}")
        return False
    except Exception:
        log.exception(f"dist watcher could not read asf:tool for r{revision}; treating it as external")
        return False


def _committer(commit: dict) -> str | None:
    value = commit.get("committer")
    return value if (isinstance(value, str) and value) else None


def _companion(siblings: set[str], artifact: str, suffixes: tuple[str, ...]) -> str | None:
    for suffix in suffixes:
        if (artifact + suffix) in siblings:
            return artifact + suffix
    return None


async def _drop_catalogued_held(
    wadcs: storage.WriteAsDistCatalogService, rules: dist.DistRules, added: dict[_ReleaseKey, _ReleaseFiles]
) -> None:
    # A release waiting for a project can come to have one without being filed: a rule or a
    # project added by hand, then the release published again and catalogued from the commit.
    # Its row would otherwise wait for a filing that is refused, the version being taken
    if not added:
        return
    async with db.session() as data:
        for row in await data.dist_held_release().all():
            if (row.id is None) or (_held_key(row) not in added):
                continue
            project = await _resolve_project(rules, data, row.area, row.subproject, row.version)
            existing = await catalogued_release(data, project.key, row.version) if (project is not None) else None
            if (project is None) or (existing is None) or (existing.phase != sql.ReleasePhase.RELEASE):
                continue
            artifacts = await data.artifact(release_key=existing.key, _unannounced=True).all()
            recorded = {(artifact.download_path_suffix, artifact.artifact_path) for artifact in artifacts}
            if any((file.dirpath, file.name) not in recorded for file in _held_files(row)):
                continue
            try:
                await wadcs.dist_held_catalogued(row.id, project.key)
            except Exception:
                log.exception(f"dist watcher failed to drop held release {row.id}, now catalogued")


async def _expand_copied(
    rules: dist.DistRules, copied: dict[_ReleaseKey, str], added: dict[_ReleaseKey, _ReleaseFiles]
) -> list[_ReleaseFiles]:
    # Publishing by copying a whole version directory across from dev is the common
    # release flow, and svn reports it as a single added directory. The files have to be
    # listed from the repository, since the commit itself never names them. A commit that
    # adds the directory and names its files as well (svn import does) already has them in
    # added, and listing them again would catalogue the same files twice. Returns the listed
    # files that belong to no release here, having no source with them
    named_dirs = {dirpath for bundle in added.values() for dirpath, _, _ in bundle.files}
    listed: dict[_ReleaseKey, _ReleaseFiles] = {}
    for relpath in copied.values():
        if any((named == relpath) or named.startswith(f"{relpath}/") for named in named_dirs):
            continue
        try:
            names = await svn.list_files(f"{constants.SVN_DIST_ROOT_URL}/{_RELEASE_PREFIX}{relpath}")
        except Exception:
            log.exception(f"dist watcher could not list {relpath}, so it stays uncatalogued")
            continue
        for name in names:
            # Each listed file is keyed the same way as a named one, so the filename can refine
            # the directory's version and a release keys alike however it was published
            path = f"{_RELEASE_PREFIX}{relpath}/{name}"
            change = rules.decompose_path(path)
            if change is not None:
                _record_decomposed(path, "A", change, listed, set(), {})
    without_source: list[_ReleaseFiles] = []
    for key, bundle in listed.items():
        existing = added.get(key)
        if existing is not None:
            existing.files.extend(bundle.files)
            existing.has_source = existing.has_source or bundle.has_source
        elif bundle.has_source:
            added[key] = bundle
        else:
            without_source.append(bundle)
    return without_source


async def _extend_releases(
    wadcs: storage.WriteAsDistCatalogService,
    extensions: list[ResolvedRelease],
    changes: _StructuralChanges,
    date: datetime.datetime,
    revision: int | None,
    committer: str | None,
) -> None:
    removed_files = set(changes.removed_files)
    for project_key, version_key, resolved_artifacts in extensions:
        artifacts = [
            dataclasses.replace(artifact, svn_revision=revision, svn_committer=committer)
            for artifact in resolved_artifacts
        ]
        try:
            error = await wadcs.release_extend_catalogued(
                project_key,
                version_key,
                date,
                artifacts,
                lambda dirpath, name: _removed(_DistFile(dirpath, name, True), changes.deleted_dirs, removed_files),
            )
        except Exception:
            log.exception(f"dist watcher failed to extend {project_key!s} {version_key!s}")
            continue
        if error is not None:
            log.warning(f"dist watcher did not extend {project_key!s} {version_key!s}: {error}")


def _held_bundle(area: str, subproject: str | None, version: str, files: list[str]) -> _ReleaseFiles | None:
    key: _ReleaseKey = (area, subproject, version.lower())
    bundles: dict[_ReleaseKey, _ReleaseFiles] = {}
    for path in files:
        _add_to_bundle(bundles, key, version, f"{_RELEASE_PREFIX}{path}", path.rsplit("/", 1)[-1])
    return bundles.get(key)


def _held_files(row: sql.DistHeldRelease) -> list[_DistFile]:
    bundle = _held_bundle(row.area, row.subproject, row.version, row.files)
    return [
        _DistFile(dirpath, name, kind is classify.FileType.SOURCE)
        for dirpath, name, kind in (bundle.files if (bundle is not None) else [])
        if analysis.is_artifact(name) and (kind not in (classify.FileType.METADATA, classify.FileType.DISALLOWED))
    ]


def _held_key(row: sql.DistHeldRelease) -> _ReleaseKey:
    return row.area, row.subproject, row.version.lower()


def _held_label(rel_files: _ReleaseFiles) -> str:
    name = f"{rel_files.committee}/{rel_files.subproject}" if rel_files.subproject else rel_files.committee
    return f"{name} {rel_files.version}"


async def _held_left_dist(
    row: sql.DistHeldRelease, removed_dirs: set[str], removed_files: set[tuple[str, str]], revision: int | None
) -> bool:
    # Whether a commit's deletions took a held release off dist, by the rule a catalogued release
    # is archived on: its last source going, or with no source its last artifact
    files = _held_files(row)
    deciding = [file for file in files if file.is_source] or files
    if not any(_removed(file, removed_dirs, removed_files) for file in deciding):
        return False
    return not await _any_on_dist(deciding, removed_dirs, removed_files, revision)


async def _hold(
    wadcs: storage.WriteAsDistCatalogService,
    held: list[_ReleaseFiles],
    date: datetime.datetime,
    revision: int | None,
    committer: str | None,
) -> None:
    # A release with no project to take it is kept for a person to file, so it isn't lost when
    # the commit that published it has gone by
    for rel_files in held:
        files = [f"{dirpath}/{name}" for dirpath, name, _ in rel_files.files]
        try:
            await wadcs.dist_held_hold(
                rel_files.committee, rel_files.subproject, rel_files.version, files, date, revision, committer
            )
        except Exception:
            log.exception(f"dist watcher failed to hold {_held_label(rel_files)} for review")


async def _holds_in_area(data: db.Session, project_key: str, version: str, committee: str) -> bool:
    # Whether the project has this version catalogued with files in the committee's dist area, the
    # way lucene/solr/8.11.4 belongs to solr although Solr's own area is solr/
    release_record = await catalogued_release(data, project_key, version)
    if release_record is None:
        return False
    in_area = await data.artifact(release_key=release_record.key, _unannounced=True).where(_in_area(committee)).all()
    return bool(in_area)


def _in_area(committee: str) -> sqlalchemy.ColumnElement[bool]:
    # Artifacts whose files sit in the committee's dist area: its own directory, or as a podling
    # the one under the Incubator, which also holds what a graduated project released before it left
    suffix = sql.validate_instrumented_attribute(sql.Artifact.download_path_suffix)
    roots = (committee, f"{dist.INCUBATOR_AREA}/{committee}")
    return sqlalchemy.or_(
        *(sqlalchemy.or_(suffix == root, suffix.startswith(f"{root}/", autoescape=True)) for root in roots)
    )


def _is_area(directory: str) -> bool:
    # A whole dist area as a path under the release root: a top-level directory, or a podling's
    # under the Incubator
    parts = directory.split("/")
    return (len(parts) == 1) or ((len(parts) == 2) and (parts[0] == dist.INCUBATOR_AREA))


async def _joinable(without_source: list[_ReleaseFiles]) -> list[_ReleaseFiles]:
    # The files added with no source that have a release waiting to take them
    if not without_source:
        return []
    async with db.session() as data:
        waiting = {_held_key(row) for row in await data.dist_held_release().all()}
    return [b for b in without_source if (b.committee, b.subproject, b.version.lower()) in waiting]


async def _join_held(
    wadcs: storage.WriteAsDistCatalogService,
    without_source: list[_ReleaseFiles],
    revision: int | None,
    committer: str | None,
) -> None:
    # Files added with no source beside them (binaries a day after the source, say) make no
    # release of their own, but they belong on one still waiting for a project
    for rel_files in without_source:
        files = [f"{dirpath}/{name}" for dirpath, name, _ in rel_files.files]
        try:
            await wadcs.dist_held_join(
                rel_files.committee, rel_files.subproject, rel_files.version, files, revision, committer
            )
        except Exception:
            log.exception(f"dist watcher failed to add files to {_held_label(rel_files)} held for review")


def _merge(merged: dict[tuple[str, str], ResolvedRelease], found: ResolvedRelease, is_new: bool) -> None:
    version = str(found.version_key).lower() if is_new else str(found.version_key)
    earlier = merged.setdefault((str(found.project_key), version), found)
    if earlier is found:
        return
    names = {artifact.artifact_path for artifact in earlier.artifacts}
    earlier.artifacts.extend(artifact for artifact in found.artifacts if artifact.artifact_path not in names)


async def _notify(
    wadcs: storage.WriteAsDistCatalogService,
    releases: list[ResolvedRelease],
    archives: list[_ResolvedArchive],
    date: datetime.datetime,
    superseded_keys: set[str],
) -> None:
    for project_key, version_key, _ in releases:
        superseded = f"{project_key!s}-{version_key!s}" in superseded_keys
        error = await wadcs.release_notify_seen(project_key, version_key, date, superseded_draft=superseded)
        if error is not None:
            log.warning(f"dist watcher could not notify for {project_key!s} {version_key!s}: {error}")
        # Every external release goes to the releases list; one for a project that
        # otherwise releases through ATR also goes to its PMC as a warning
        error = await wadcs.release_warn_unmanaged(project_key, version_key, date)
        if error is not None:
            log.warning(f"dist watcher could not warn about {project_key!s} {version_key!s}: {error}")
    for project_key, version_key in archives:
        error = await wadcs.release_notify_archived(project_key, version_key, date)
        if error is not None:
            log.warning(f"dist watcher could not notify archival for {project_key!s} {version_key!s}: {error}")


async def _on_dist(path: str, revision: int | None) -> bool:
    # Whether a file under the release root was on dist once the commit was made. With no
    # revision to ask at, or a failed read, it's taken as still there: a release wrongly left
    # current can be archived later, where one wrongly archived drops off the download pages
    if revision is None:
        return True
    try:
        return await svn.path_exists(f"{constants.SVN_DIST_ROOT_URL}/{_RELEASE_PREFIX}{path}", revision)
    except Exception:
        log.exception(f"dist watcher could not look for {path} on dist; treating it as still there")
        return True


def _report(
    releases: list[ResolvedRelease],
    supersessions: list[_SupersededDraft],
    archives: list[_ResolvedArchive],
    extensions: list[ResolvedRelease],
    date: datetime.datetime,
) -> None:
    for project_key, version_key, author_asf_uid in supersessions:
        log.info(
            f"dist watcher (report mode) would supersede in-progress draft {project_key!s} {version_key!s} "
            f"(notifying {author_asf_uid or 'unknown author'}) before cataloguing the published release"
        )
    for project_key, version_key, artifacts in releases:
        log.info(
            f"dist watcher (report mode) would catalogue release {project_key!s} {version_key!s} "
            f"(released {date.date()}) with {len(artifacts)} artifact(s)"
        )
    for project_key, version_key, artifacts in extensions:
        log.info(
            f"dist watcher (report mode) would extend release {project_key!s} {version_key!s} "
            f"with any it lacks of {len(artifacts)} artifact(s)"
        )
    for project_key, version_key in archives:
        log.info(
            f"dist watcher (report mode) would archive release {project_key!s} {version_key!s} as of {date.date()}"
        )


async def _resolve_changes(
    rules: dist.DistRules,
    data: db.Session,
    added: dict[_ReleaseKey, _ReleaseFiles],
    removed_dirs: set[str],
    removed_files: list[tuple[str, str]],
    revision: int | None = None,
) -> tuple[
    list[ResolvedRelease], list[_SupersededDraft], list[_ResolvedArchive], list[_ReleaseFiles], list[ResolvedRelease]
]:
    # revision is the commit's own, the one dist is asked at for what the commit left. Without
    # one, every file the commit didn't delete is taken as still there
    releases: dict[tuple[str, str], ResolvedRelease] = {}
    extensions: dict[tuple[str, str], ResolvedRelease] = {}
    supersessions: list[_SupersededDraft] = []
    held: list[_ReleaseFiles] = []
    for rel_files in sorted(added.values(), key=lambda r: (r.committee, r.subproject or "", r.version)):
        resolution = await _resolve_release(rules, data, rel_files)
        if resolution.catalogue is not None:
            _merge(releases, resolution.catalogue, resolution.is_new)
        if resolution.extend is not None:
            _merge(extensions, resolution.extend, is_new=False)
        if (resolution.supersede is not None) and (resolution.supersede not in supersessions):
            supersessions.append(resolution.supersede)
        if resolution.hold is not None:
            held.append(resolution.hold)
    archives = await _resolve_removals(rules, data, added, removed_dirs, removed_files, revision)
    return list(releases.values()), supersessions, archives, held, list(extensions.values())


async def _resolve_project(
    rules: dist.DistRules, data: db.Session, committee: str, subproject: str | None, version: str
) -> sql.Project | None:
    # Resolve against what ATR already has, via the same remaps and candidate keys
    # as the backfill. The watcher never invents projects; a release with none is held for review
    remapped = rules.project_remap(committee, subproject)
    candidates = [remapped] if remapped is not None else dist.candidate_keys(committee, subproject)
    existing: list[sql.Project] = []
    for candidate in candidates:
        project = await data.project(key=candidate).get()
        if project is None:
            continue
        # A remap is a checked decision; a name that just happens to match is not
        if (remapped is not None) or await _publishes_in_area(data, project, committee):
            existing.append(project)
    if existing:
        return await _best_candidate(data, existing, committee, version)
    # A top-level release under a committee with only one project can only be that project's
    # (trafficserver/ -> trafficserver-traffic-server), as in the backfill. Not the Incubator though,
    # as its top level is a shared area rather than a product's
    if (subproject is not None) or (remapped is not None) or (committee == dist.INCUBATOR_AREA):
        return None
    projects = await data.project(committee_key=committee, _committee=False).all()
    return projects[0] if (len(projects) == 1) else None


async def _resolve_removals(
    rules: dist.DistRules,
    data: db.Session,
    added: dict[_ReleaseKey, _ReleaseFiles],
    removed_dirs: set[str],
    removed_files: list[tuple[str, str]],
    revision: int | None = None,
) -> list[_ResolvedArchive]:
    if not (removed_dirs or removed_files):
        return []
    # A release getting a source published in this same commit is being replaced or moved, not
    # retired, so losing files here does not archive it - even one ATR already holds, which
    # _resolve_release skips
    published = await _published_release_keys(rules, data, added)
    retired: list[_RetiredRelease] = []
    gone_files = set(removed_files)
    for directory in sorted(removed_dirs):
        retired += await _resolve_removed_directory(data, directory, removed_dirs, gone_files, revision)
    for download_path_suffix, artifact_path in sorted(gone_files):
        resolved_file = await _resolve_removed_file(
            data, download_path_suffix, artifact_path, removed_dirs, gone_files, revision
        )
        if resolved_file is not None:
            retired.append(resolved_file)
    archives: list[_ResolvedArchive] = []
    archived_keys: set[str] = set()
    for project_key, version_key, release_key in retired:
        if (release_key.lower() in published) or (release_key in archived_keys):
            continue
        archives.append((project_key, version_key))
        archived_keys.add(release_key)
    return archives


async def _resolve_removed_directory(
    data: db.Session,
    directory: str,
    removed_dirs: set[str],
    removed_files: set[tuple[str, str]],
    revision: int | None = None,
) -> list[_RetiredRelease]:
    # The artifacts table names every release with files under the directory, however it was
    # filed: under a remapped project, at a version only its filenames carry, or beside another
    # release. The path itself can't say any of that, so it's never used to pick the release
    via = sql.validate_instrumented_attribute
    inside = await (
        data.artifact(_release=True, _unannounced=True)
        .where(
            sqlalchemy.or_(
                via(sql.Artifact.download_path_suffix) == directory,
                via(sql.Artifact.download_path_suffix).startswith(f"{directory}/", autoescape=True),
            )
        )
        .all()
    )
    releases = {artifact.release.key: artifact.release for artifact in inside if artifact.release is not None}
    if not releases:
        log.warning(f"dist watcher saw {directory} removed from dist, but no catalogued release has files there")
        return []
    retired: list[_RetiredRelease] = []
    for release_key, release_record in sorted(releases.items()):
        if release_record.is_archived or _awaiting_announce(release_record, f"the {directory} directory"):
            continue
        artifacts = await data.artifact(release_key=release_key, _unannounced=True).all()
        if await _remains_on_dist(artifacts, removed_dirs, removed_files, revision):
            log.info(f"dist watcher saw {directory} removed, but {release_key} still has a source on dist")
            continue
        keys = _safe_keys(release_record.project_key, release_record.version)
        if keys is not None:
            retired.append((keys[0], keys[1], release_record.key))
    return retired


async def _resolve_removed_file(
    data: db.Session,
    download_path_suffix: str,
    artifact_path: str,
    removed_dirs: set[str],
    removed_files: set[tuple[str, str]],
    revision: int | None = None,
) -> _RetiredRelease | None:
    # The artifacts table is authoritative: it names the release the file belongs to, whether
    # ATR classified it as the source, and (via the release) whether it's already archived.
    # Only a source going can retire the release, and only once the commit leaves none of its
    # sources on dist, so dropping the .zip beside a .tar.gz keeps it current. A companion or a
    # binary leaves it be, and a file ATR never catalogued has no row to match
    artifact = await data.artifact(
        download_path_suffix=download_path_suffix,
        artifact_path=artifact_path,
        classification=classify.FileType.SOURCE.value,
        _release=True,
        _unannounced=True,
    ).get()
    if artifact is None:
        return None
    release_record = artifact.release
    if (release_record is None) or release_record.is_archived:
        return None
    if _awaiting_announce(release_record, f"{download_path_suffix}/{artifact_path}"):
        return None
    artifacts = await data.artifact(release_key=release_record.key, _unannounced=True).all()
    if await _remains_on_dist(artifacts, removed_dirs, removed_files, revision):
        return None
    keys = _safe_keys(release_record.project_key, release_record.version)
    if keys is None:
        return None
    project_key, version_key = keys
    return project_key, version_key, release_record.key


async def _published_release_keys(
    rules: dist.DistRules, data: db.Session, added: dict[_ReleaseKey, _ReleaseFiles]
) -> set[str]:
    # The release keys getting a source published in this commit, resolved the same way
    # _resolve_release resolves projects, so an archival can tell a replace from a retirement.
    # Lowercased, since the catalogue may spell the version differently from this commit
    keys: set[str] = set()
    for rel_files in added.values():
        project = await _resolve_project(rules, data, rel_files.committee, rel_files.subproject, rel_files.version)
        if project is not None:
            keys.add(f"{project.key}-{rel_files.version}".lower())
    return keys


async def _publishes_in_area(data: db.Session, project: sql.Project, committee: str) -> bool:
    # Whether a name under committee/ can mean this project. One of the committee's own always
    # can. Another committee's only where it already has files here, the way hadoop/ozone/ holds
    # Ozone's early releases - otherwise camel/karaf, with no camel-karaf to take it, would be
    # filed as a release of Karaf
    if project.committee_key == committee:
        return True
    query = data.artifact(project_key=project.key, _unannounced=True).where(_in_area(committee))
    return bool(await query.limit(1).all())


async def _draft_author(data: db.Session, release_record: sql.Release) -> str | None:
    # Who last worked the draft, so the wipe can tell them. latest_revision_number is the
    # bare revision number, not the composite key, so it's paired with the release key
    number = release_record.latest_revision_number
    if number is None:
        return None
    revision = await data.revision(release_key=release_record.key, number=number).get()
    return revision.asfuid if revision is not None else None


async def _resolve_release(rules: dist.DistRules, data: db.Session, rel_files: _ReleaseFiles) -> _ReleaseResolution:
    project = await _resolve_project(rules, data, rel_files.committee, rel_files.subproject, rel_files.version)
    if project is None:
        log.info(f"dist commit for unknown project: {_held_label(rel_files)}")
        return _ReleaseResolution(None, None, rel_files)
    existing = await catalogued_release(data, project.key, rel_files.version)
    # A release the catalogue already holds keeps its spelling; a new one takes the one dist writes
    version = existing.version if (existing is not None) else rel_files.version
    keys = _safe_keys(project.key, version)
    if keys is None:
        return _ReleaseResolution(None, None)
    project_key, version_key = keys
    supersede: _SupersededDraft | None = None
    if existing is not None:
        if existing.phase == sql.ReleasePhase.RELEASE:
            if not existing.is_archived:
                # Already catalogued as a current release, whether by ATR or an earlier watcher pass
                extend = ResolvedRelease(project_key, version_key, _artifacts(rel_files))
                return _ReleaseResolution(None, None, extend=extend)
            # Archived when its files left dist, now published again: catalogue over the top so
            # catalogue_release restores it and refreshes its files
            return _ReleaseResolution(ResolvedRelease(project_key, version_key, _artifacts(rel_files)), None)
        if existing.phase == sql.ReleasePhase.RELEASE_PREVIEW:
            # A preview is past its vote, so its files are expected on dist - most likely from ATR's
            # own publish - and it's waiting to be announced. Leave it for the announce to finish
            return _ReleaseResolution(None, None)
        # ATR still holds an in-progress draft of a version that has now been published
        # outside ATR. The draft is stale, so flag it to be wiped and its author told,
        # then catalogue the published release over the top
        author = await _draft_author(data, existing)
        supersede = _SupersededDraft(project_key, version_key, author)
    catalogue = ResolvedRelease(project_key, version_key, _artifacts(rel_files))
    return _ReleaseResolution(catalogue, supersede, is_new=existing is None)


def _revision(commit: dict) -> int | None:
    try:
        return int(str(commit.get("id")))
    except ValueError:
        return None


def _safe_keys(project_key: str, version: str) -> tuple[safe.ProjectKey, safe.VersionKey] | None:
    try:
        return safe.ProjectKey(project_key), safe.VersionKey(version)
    except ValueError:
        log.warning(f"dist commit version {version!r} for {project_key} is not a valid version key; skipping")
        return None


def _sbom_companion(siblings: set[str], artifact: str) -> str | None:
    # Unlike a signature or a checksum, an SBOM can stand in place of the artifact extension rather
    # than sit on the end of the whole name
    for candidate in analysis.sbom_candidates(artifact, analysis.SBOM_SUFFIXES):
        if candidate in siblings:
            return candidate
    return None


def _add_to_bundle(
    added: dict[_ReleaseKey, _ReleaseFiles], key: _ReleaseKey, written_version: str, path: str, filename: str
) -> None:
    # Record one added artifact file against its release's bundle, classified once, so companions
    # pair from the same directory later and a source artifact marks the bundle as a real release
    committee, subproject, _ = key
    bundle = added.get(key)
    if bundle is None:
        bundle = _ReleaseFiles(committee, subproject, written_version)
        added[key] = bundle
    rel = path.removeprefix(_RELEASE_PREFIX)
    dirpath = rel.rsplit("/", 1)[0] if "/" in rel else ""
    file_type = classify.classify_path(pathlib.PurePosixPath(rel))
    bundle.files.append((dirpath, filename, file_type))
    if file_type is classify.FileType.SOURCE:
        bundle.has_source = True


def _record_decomposed(
    path: str,
    flags: str,
    change: tuple[str, dist.Decomposed, bool, str | None],
    added: dict[_ReleaseKey, _ReleaseFiles],
    removed_dirs: set[str],
    copied: dict[_ReleaseKey, str],
) -> None:
    # A version directory deleted whole is an archival, one added whole is a copy to expand
    # later, and an added file joins its release's bundle. Only a directory that carries a
    # version counts as deleted, so a product's or a podling's whole area going (a move on
    # graduation, say) doesn't sweep up every release under it
    committee, decomposed, is_dir, filename = change
    if decomposed.version is None:
        # No version means no release to key on
        return
    # aries/sling/felix ship each maven module as its own release; collapse to the component
    subproject = dist.module_component(committee, decomposed.subproject) or decomposed.subproject
    key: _ReleaseKey = (committee, subproject, decomposed.version)
    relpath = path.removeprefix(_RELEASE_PREFIX).rstrip("/")
    if flags.startswith("D") and is_dir:
        removed_dirs.add(relpath)
    elif flags.startswith("A") and is_dir:
        copied[key] = relpath
    elif flags.startswith("A") and (filename is not None):
        written_version = decomposed.written_version or decomposed.version
        _add_to_bundle(added, key, written_version, path, filename)


async def _remains_on_dist(
    artifacts: Sequence[sql.Artifact],
    removed_dirs: set[str],
    removed_files: set[tuple[str, str]],
    revision: int | None,
) -> bool:
    # Whether the commit leaves any of the release's sources on dist. Binaries left behind don't
    # keep a release current. A release with no source row is judged on all its files, and a file
    # with no recorded directory can't be shown to have gone
    files: list[_DistFile] = []
    for artifact in artifacts:
        if artifact.download_path_suffix is None:
            return True
        is_source = artifact.classification == classify.FileType.SOURCE.value
        files.append(_DistFile(artifact.download_path_suffix, artifact.artifact_path, is_source))
    deciding = [file for file in files if file.is_source] or files
    return await _any_on_dist(deciding, removed_dirs, removed_files, revision)


def _removed(file: _DistFile, removed_dirs: set[str], removed_files: set[tuple[str, str]]) -> bool:
    # Whether the commit deleted the file, on its own or with a directory above it
    if (file.dirpath, file.name) in removed_files:
        return True
    return any((file.dirpath == gone) or file.dirpath.startswith(f"{gone}/") for gone in removed_dirs)


def _removed_artifact_file(path: str) -> tuple[str, str] | None:
    # A lone deleted file as its directory and name, for an artifacts-table lookup. Companions
    # and other non-artifacts have no row of their own, so they're left out
    rel = path.removeprefix(_RELEASE_PREFIX)
    if "/" not in rel:
        return None
    dirpath, filename = rel.rsplit("/", 1)
    if not analysis.is_artifact(filename):
        return None
    return dirpath, filename


def _structural_changes(rules: dist.DistRules, changed: dict) -> _StructuralChanges:
    # Group added files by release so we can record their artifacts, and collect deleted version
    # directories and individually deleted artifact files to resolve later against the artifacts
    # table - which knows their release, whether they're the source, and its archive state, so
    # no decomposition or reclassification is needed for them here. A version directory added
    # whole is kept aside, since its files are not in the commit
    added: dict[_ReleaseKey, _ReleaseFiles] = {}
    removed_dirs: set[str] = set()
    removed_files: list[tuple[str, str]] = []
    copied: dict[_ReleaseKey, str] = {}
    deleted_dirs: set[str] = set()
    for raw_path, info in changed.items():
        path = str(raw_path)
        if not path.startswith(_RELEASE_PREFIX):
            continue
        flags = str(info.get("flags", "")) if isinstance(info, dict) else ""
        if flags.startswith("D") and path.endswith("/"):
            deleted_dirs.add(path.removeprefix(_RELEASE_PREFIX).rstrip("/"))
        if flags.startswith("D") and not path.endswith("/"):
            removed_file = _removed_artifact_file(path)
            if removed_file is not None:
                removed_files.append(removed_file)
            continue
        change = rules.decompose_path(path)
        if change is None:
            continue
        _record_decomposed(path, flags, change, added, removed_dirs, copied)
    with_source = {key: bundle for key, bundle in added.items() if bundle.has_source}
    return _StructuralChanges(
        added=with_source,
        removed_dirs=removed_dirs,
        removed_files=removed_files,
        copied=copied,
        deleted_dirs=deleted_dirs,
        without_source=[bundle for bundle in added.values() if not bundle.has_source],
    )


def _with_commits(
    artifacts: list[release.ArtifactInput], commits: dict[str, dict[str, int | str]]
) -> list[release.ArtifactInput]:
    stamped: list[release.ArtifactInput] = []
    for artifact in artifacts:
        commit = commits.get(f"{artifact.download_path_suffix}/{artifact.artifact_path}", {})
        revision = commit.get("revision")
        committer = commit.get("committer")
        stamped.append(
            dataclasses.replace(
                artifact,
                svn_revision=revision if isinstance(revision, int) else None,
                svn_committer=committer if isinstance(committer, str) else None,
            )
        )
    return stamped


def _airflow_bundle_area(rules: dist.DistRules, bundle: _ReleaseFiles) -> str | None:
    if bundle.committee != "airflow":
        return None
    for dirpath, _name, _kind in bundle.files:
        # dirpath is under the release root and leads with the committee, so drop that segment
        area = rules.airflow_provider_area("airflow", tuple(dirpath.split("/")[1:]))
        if area is not None:
            return area
    return None


def _airflow_file_kind(name: str, kind: classify.FileType) -> classify.FileType:
    # The batch source stays the release's source; a provider package that classified as source is a
    # binary of the batch, and companions keep their kind
    if dist.airflow_calver_date(name) is not None:
        return classify.FileType.SOURCE
    if kind is classify.FileType.SOURCE:
        return classify.FileType.BINARY
    return kind


def _collapse_airflow_providers(
    rules: dist.DistRules,
    added: dict[tuple[str, str | None, str], _ReleaseFiles],
) -> dict[tuple[str, str | None, str], _ReleaseFiles]:
    # Airflow ships its providers as a calver batch: a dated source plus that day's provider
    # packages, flat in one dir. Collapse the per-provider bundles this commit produced into one
    # release per area keyed by the batch's calver date, source kept as source and the rest binaries.
    # A commit with no batch source is left as it decomposed
    date_by_area: dict[str, str] = {}
    keys_by_area: dict[str, list[tuple[str, str | None, str]]] = {}
    for key, bundle in added.items():
        area = _airflow_bundle_area(rules, bundle)
        if area is None:
            continue
        keys_by_area.setdefault(area, []).append(key)
        for _dirpath, name, _kind in bundle.files:
            date = dist.airflow_calver_date(name)
            if date is not None:
                date_by_area[area] = date
    for area, date in date_by_area.items():
        merged = _ReleaseFiles("airflow", area, date)
        for key in keys_by_area[area]:
            for dirpath, name, kind in added.pop(key).files:
                merged_kind = _airflow_file_kind(name, kind)
                merged.files.append((dirpath, name, merged_kind))
                if merged_kind is classify.FileType.SOURCE:
                    merged.has_source = True
        added[("airflow", area, date)] = merged
    return added
