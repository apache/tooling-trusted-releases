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

"""Apache specific data-sources."""

from __future__ import annotations

import dataclasses
import datetime
import re
import urllib.parse
from typing import TYPE_CHECKING, Annotated, Any, Final, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

import aiohttp
import defusedxml.ElementTree as ElementTree
import pydantic
import pydantic_xml
import sqlalchemy.dialects.sqlite as sqlite

import atr.cache as cache
import atr.catalog_site as catalog_site
import atr.config as config
import atr.constants as constants
import atr.db as db
import atr.log as log
import atr.models.helpers as helpers
import atr.models.safe as safe
import atr.models.schema as schema
import atr.models.sql as sql
import atr.notify as notify
import atr.storage as storage
import atr.util as util

_WHIMSY_COMMITTEE_INFO_URL: Final[str] = "https://whimsy.apache.org/public/committee-info.json"
_WHIMSY_COMMITTEE_RETIRED_URL: Final[str] = "https://whimsy.apache.org/public/committee-retired.json"
_WHIMSY_PEOPLE_URL: Final[str] = "https://whimsy.apache.org/public/public_ldap_people.json"
_WHIMSY_PROJECTS_URL: Final[str] = "https://whimsy.apache.org/public/public_ldap_projects.json"
_PROJECTS_COMMITTEE_URL: Final[str] = "https://projects.apache.org/json/foundation/committees.json"
_PROJECTS_GROUPS_URL: Final[str] = "https://projects.apache.org/json/foundation/groups.json"
# The Incubator's own record of every podling, past and present, which clutch, Whimsy and
# projects.apache.org are all built from. Only this has where a graduated podling went
_PODLINGS_URL: Final[str] = "https://svn.apache.org/repos/asf/incubator/public/trunk/content/podlings.xml"
_PODLING_STATUSES: Final[frozenset[str]] = frozenset({"current", "graduated", "retired"})
# Live PMCs that a podling can't graduate into, even if its resolution URL links to their sites
_NOT_DESTINATIONS: Final[frozenset[str]] = frozenset({"attic", "incubator"})
_PONYMAIL_LISTS_URL: Final[str] = "https://lists.apache.org/api/preferences.lua"


class RosterCountDetails(schema.Strict):
    members: int
    owners: int


class LDAPProjectsData(schema.Strict):
    last_timestamp: str = schema.alias("lastTimestamp")
    project_count: int
    roster_counts: dict[str, RosterCountDetails]
    projects: Annotated[list[LDAPProject], helpers.DictToList(key="name")]

    @property
    def last_time(self) -> datetime.datetime:
        return datetime.datetime.strptime(self.last_timestamp, "%Y%m%d%H%M%S%z")


class LDAPProject(schema.Strict):
    name: str
    create_timestamp: str = schema.alias("createTimestamp")
    modify_timestamp: str = schema.alias("modifyTimestamp")
    member_count: int
    owner_count: int
    members: list[str]
    owners: list[str]
    pmc: bool = False
    podling: str | None = None


class User(schema.Strict):
    id: str
    name: str
    date: str | None = None


class Committee(schema.Strict):
    chair: str
    charter: str | None = None
    established: str
    group: str
    homepage: str
    id: str
    name: str
    rdf: str | None = None
    reporting: int | None = None
    roster: Annotated[list[User], helpers.DictToList(key="id")]
    shortdesc: str


class WhimsyCommittee(schema.Strict):
    name: str
    display_name: str
    site: str | None
    description: str | None
    mail_list: str
    established: str | None
    report: list[str]
    chair: Annotated[list[User], helpers.DictToList(key="id")]
    roster_count: int
    roster: Annotated[list[User], helpers.DictToList(key="id")]
    pmc: bool


class WhimsyCommitteeData(schema.Strict):
    last_updated: str
    committee_count: int
    pmc_count: int
    roster_counts: dict[str, int] = schema.factory(dict)
    officers: dict[str, Any] = schema.factory(dict)
    board: dict[str, Any] = schema.factory(dict)
    committees: Annotated[list[WhimsyCommittee], helpers.DictToList(key="name")]
    next_board_meetings: dict[str, Any] = schema.alias_opt("nextBoardMeetings")


class RetiredCommittee(schema.Strict):
    name: str
    display_name: str
    retired: str
    retired_date: str | None = None
    description: str | None


class RetiredCommitteeData(schema.Strict):
    last_updated: str
    retired_count: int
    retired: Annotated[list[RetiredCommittee], helpers.DictToList(key="name")]


class PodlingResolution(pydantic_xml.BaseXmlModel, tag="resolution", search_mode="unordered"):
    url: str | None = pydantic_xml.attr(default=None)
    tlp: str | None = pydantic_xml.attr(default=None)


class Podling(pydantic_xml.BaseXmlModel, tag="podling", search_mode="unordered"):
    name: str = pydantic_xml.attr()
    resource: str = pydantic_xml.attr()
    status: str = pydantic_xml.attr()
    enddate: str | None = pydantic_xml.attr(default=None)
    # Other resource names the podling has gone by. These mix earlier names (dlab for datalab), the
    # PMC it graduated as (oltu for amber), and the project it was folded into (ode for agila)
    resource_aliases: str | None = pydantic_xml.attr(name="resourceAliases", default=None)
    resolution: PodlingResolution | None = pydantic_xml.element(tag="resolution", default=None)

    @property
    def aliases(self) -> list[str]:
        if self.resource_aliases is None:
            return []
        return [alias.strip().lower() for alias in self.resource_aliases.split(",") if alias.strip()]

    @property
    def destination_host(self) -> str | None:
        # Where a podling graduated into, as the host of its resolution URL, so
        # phoenix.apache.org for https://phoenix.apache.org/omid.html. Only a host directly
        # under apache.org can name a committee
        if (self.resolution is None) or (self.resolution.url is None):
            return None
        host = urllib.parse.urlparse(self.resolution.url.strip()).hostname
        if (host is None) or (not host.endswith(".apache.org")):
            return None
        label = host.removesuffix(".apache.org")
        if (not label) or ("." in label):
            return None
        return host

    @property
    def display_name(self) -> str:
        return self.name.strip()

    @property
    def ended(self) -> datetime.datetime | None:
        return _retirement_datetime(self.enddate)

    @property
    def graduated_as_tlp(self) -> bool:
        return (self.resolution is not None) and (self.resolution.tlp == "true")

    @property
    def key(self) -> str:
        return self.resource.strip().lower()


class CommitteeState(NamedTuple):
    is_podling: bool
    is_archived: bool


@dataclasses.dataclass(frozen=True)
class _Rename:
    # A live podling committee that podlings.xml now knows under a new key. Any refused projects
    # are left under the old committee for an admin, with the writer's reason
    old: str
    new: str
    moved: tuple[str, ...] = ()
    refused: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class _Graduation:
    # A podling that graduated into another project. With no destination, ATR couldn't tell
    # where it went, so it was left alone for an admin
    key: str
    name: str
    destination: str | None
    moved: tuple[str, ...] = ()


class GroupsData(helpers.DictRoot[list[str]]):
    pass


class MailingListsData(schema.Subset):
    lists: dict[str, dict[str, Any]] = pydantic.Field(min_length=1)


class LDAPPersonEntry(schema.Subset):
    name: str


class LDAPPeopleData(schema.Subset):
    people_count: int
    people: dict[str, LDAPPersonEntry]


async def get_committee_data() -> dict[str, Committee]:
    """Returns the list of committees from projects.a.o."""

    async with util.create_secure_session() as session:
        async with session.get(_PROJECTS_COMMITTEE_URL) as response:
            response.raise_for_status()
            data: list = await response.json()

    return {c.get("id"): Committee.model_validate(c) for c in data}


async def get_groups_data() -> GroupsData:
    """Returns LDAP Groups with their members."""

    async with util.create_secure_session() as session:
        async with session.get(_PROJECTS_GROUPS_URL) as response:
            response.raise_for_status()
            data = await response.json()
    return GroupsData.model_validate(data)


async def get_ldap_projects_data() -> LDAPProjectsData:
    async with util.create_secure_session() as session:
        async with session.get(_WHIMSY_PROJECTS_URL) as response:
            response.raise_for_status()
            data = await response.json()

    return LDAPProjectsData.model_validate(data)


async def get_mailing_lists_data() -> MailingListsData | None:
    try:
        async with util.create_secure_session(timeout=util.LISTS_APACHE_TIMEOUT) as session:
            async with session.get(_PONYMAIL_LISTS_URL) as response:
                response.raise_for_status()
                return MailingListsData.model_validate(await response.json())
    except (aiohttp.ClientError, TimeoutError, ValueError) as e:
        log.warning(f"Could not refresh mailing lists: {e}")
        return None


async def get_people_data() -> LDAPPeopleData:
    """Returns the full roster of ASF accounts with display names."""

    async with util.create_secure_session() as session:
        async with session.get(_WHIMSY_PEOPLE_URL) as response:
            response.raise_for_status()
            data = await response.json()

    return LDAPPeopleData.model_validate(data)


async def get_podlings_data() -> list[Podling]:
    """Returns every podling, past and present, from the Incubator's podlings.xml."""

    async with util.create_secure_session() as session:
        async with session.get(_PODLINGS_URL) as response:
            response.raise_for_status()
            content = await response.read()

    return parse_podlings(content)


async def get_retired_committee_data() -> RetiredCommitteeData:
    """Returns the list of retired committees."""

    async with util.create_secure_session() as session:
        async with session.get(_WHIMSY_COMMITTEE_RETIRED_URL) as response:
            response.raise_for_status()
            data = await response.json()

    return RetiredCommitteeData.model_validate(data)


async def get_whimsy_committee_data() -> WhimsyCommitteeData:
    """Returns the list of currently active committees."""

    async with util.create_secure_session() as session:
        async with session.get(_WHIMSY_COMMITTEE_INFO_URL) as response:
            response.raise_for_status()
            data = await response.json()

    return WhimsyCommitteeData.model_validate(data)


def parse_podlings(content: bytes | str) -> list[Podling]:
    # The file is edited by hand, so a bad podling is skipped and logged rather than failing the
    # whole metadata update, though a file that won't parse at all still fails. An ended podling
    # without a usable end date is skipped too, as it would otherwise be archived undated
    root = ElementTree.fromstring(content)
    if root.tag != "podlings":
        raise ValueError(f"Expected podlings.xml to have a podlings root, got {root.tag!r}")
    podlings = []
    for element in root.findall("podling"):
        label = element.get("resource") or element.get("name") or "?"
        try:
            podling = Podling.from_xml_tree(element)
        except pydantic.ValidationError as exc:
            log.warning(f"skipping malformed podling {label!r}: {exc}")
            continue
        if not podling.key:
            log.warning(f"skipping podling {label!r} with no resource")
            continue
        if podling.status not in _PODLING_STATUSES:
            log.warning(f"skipping podling {podling.key} with unknown status {podling.status!r}")
            continue
        if (podling.status != "current") and (podling.ended is None):
            log.warning(f"skipping {podling.status} podling {podling.key} with end date {podling.enddate!r}")
            continue
        podlings.append(podling)
    return podlings


async def update_metadata() -> tuple[int, int]:
    """Update committees, podlings, people and retirements from Whimsy, LDAP and podlings.xml.

    Projects only move when a podling graduates into another project, or is renamed. The
    catalogue was seeded once from DOAP files and dist, and since then projects are made and
    edited in ATR, from where projects.apache.org now reads them.
    """

    ldap_projects = await get_ldap_projects_data()
    people = await get_people_data()
    podlings = await get_podlings_data()
    whimsy_committees = await get_whimsy_committee_data()
    committees = await get_committee_data()
    retired_committees = await get_retired_committee_data()
    mailing_lists = await get_mailing_lists_data()

    podling_keys = {podling.key for podling in podlings}
    current_podlings = [podling for podling in podlings if podling.status == "current"]
    graduated_podlings = [podling for podling in podlings if podling.status == "graduated"]
    retired_podlings: Mapping[str, Podling] = {
        podling.key: podling for podling in podlings if podling.status == "retired"
    }

    ldap_projects_by_name: Mapping[str, LDAPProject] = {p.name: p for p in ldap_projects.projects}
    whimsy_committees_by_name: Mapping[str, WhimsyCommittee] = {c.name: c for c in whimsy_committees.committees}

    added_count = 0
    updated_count = 0

    async with db.session() as data:
        async with data.begin():
            await _update_people(data, people)
            before = await _committee_states(data)

            added, updated = await _update_committees(
                data, ldap_projects, whimsy_committees_by_name, committees, mailing_lists
            )
            added_count += added
            updated_count += updated

            graduated_pmcs = [
                podling for podling in graduated_podlings if _is_ldap_pmc(podling.key, ldap_projects_by_name)
            ]
            renamed = await _renamed_podlings(data, [*current_podlings, *graduated_pmcs], podling_keys)
            added, updated = await _update_podlings(
                data,
                current_podlings,
                ldap_projects_by_name,
                mailing_lists,
                {podling.key for podling in renamed.values()},
            )
            added_count += added
            updated_count += updated

            added, updated = await _update_tooling(data, ldap_projects_by_name, mailing_lists)
            added_count += added
            updated_count += updated

            await _update_mailing_lists(data, mailing_lists)

            graduations = await _update_graduations(data, graduated_podlings, ldap_projects_by_name)
            updated_count += sum(1 for graduation in graduations if graduation.destination is not None)

            current_keys = {p.name for p in ldap_projects.projects if p.pmc is True}
            current_keys.update(podling.key for podling in current_podlings)
            current_keys.add("tooling")
            updated_count += await _update_retirements(data, current_keys, retired_committees, retired_podlings)
            after = await _committee_states(data)

    _audit_committee_changes(before, after, graduations, renamed)

    # Notifications are written in their own sessions, so only once the update has committed, and
    # graduations go first so a rename that fails can't lose them
    for graduation in graduations:
        await _notify_graduation(graduation)

    # The catalogue writer commits as it goes, so renames are done once the update has committed
    renames = await _update_renames(renamed, ldap_projects_by_name)
    updated_count += sum(1 for rename in renames if not rename.refused)
    for rename in renames:
        await _notify_rename(rename)

    return added_count, updated_count


async def _archive_renamed_committee(key: str) -> None:
    async with db.session() as data:
        async with data.begin():
            committee = await data.committee(key=key).demand(RuntimeError(f"Committee {key} not found"))
            committee.is_archived = True
            committee.archived = datetime.datetime.now(datetime.UTC)
            committee.mark_updated(by=constants.SYSTEM_SERVICE_UID, update_type=sql.UpdateType.BOOTSTRAP)


def _audit_committee_change(key: str, is_podling: bool, change: str, destination: str | None) -> None:
    storage.audit(
        action="committee_lifecycle",
        asf_uid=constants.SYSTEM_SERVICE_UID,
        committee_key=key,
        is_podling=is_podling,
        committee_change=change,
        destination=destination,
    )


def _audit_committee_changes(
    before: Mapping[str, CommitteeState],
    after: Mapping[str, CommitteeState],
    graduations: Sequence[_Graduation],
    renamed: Mapping[str, Podling],
) -> None:
    destinations = {graduation.key: graduation.destination for graduation in graduations if graduation.destination}
    previous = {podling.key: before[old] for old, podling in renamed.items()} | dict(before)
    for key, now in sorted(after.items()):
        was = previous.get(key)
        change = "graduated" if key in destinations else _committee_change(was, now)
        if change is not None:
            _audit_committee_change(key, (was or now).is_podling, change, destinations.get(key))


def _committee_change(was: CommitteeState | None, now: CommitteeState) -> str | None:
    if was is None:
        return "established"
    if was.is_podling and (not now.is_podling):
        return "graduated"
    if was.is_archived == now.is_archived:
        return None
    return "retired" if now.is_archived else "restored"


async def _committee_states(data: db.Session) -> dict[str, CommitteeState]:
    return {
        committee.key: CommitteeState(committee.is_podling, committee.is_archived)
        for committee in await data.committee().all()
    }


async def _fold_renamed_podling(old: str, podling: Podling) -> _Rename:
    # The project under the old key is renamed into place, which keeps its settings and its
    # releases' stored dist paths, and every project then moves to the new committee. The catalogue
    # writer refuses a project with releases under way, so those are left for an admin
    new = podling.key
    async with db.session() as data:
        keys = sorted(project.key for project in await data.project(committee_key=old).all())
    moved: list[str] = []
    refused: list[str] = []
    async with storage.write_as_system(storage.WriteAsPodlingRenameService) as service:
        for key in keys:
            try:
                if key == old:
                    name = f"Apache {podling.display_name}"
                    await service.catalogue_rename_project(safe.ProjectKey(old), safe.ProjectKey(new), name)
                    key = new
                await service.catalogue_move_project(safe.ProjectKey(key), safe.CommitteeKey(new))
            except storage.AccessError as exc:
                refused.append(f"{key} ({str(exc).rstrip('.')})")
                continue
            moved.append(key)
    if not refused:
        await _archive_renamed_committee(old)
        _audit_committee_change(old, True, "renamed", new)
    log.info(f"podling {old} was renamed {new}, so moved {', '.join(moved) or 'nothing'} into it")
    return _Rename(old=old, new=new, moved=tuple(moved), refused=tuple(refused))


async def _graduation_destination(
    data: db.Session, podling: Podling, ldap_projects_by_name: Mapping[str, LDAPProject]
) -> str | None:
    # The resolution host names a committee by its key (phoenix.apache.org) or by its mail domain
    # (hc.apache.org for httpcomponents). Projects only move to a live PMC in both LDAP and ATR,
    # and only when the host names exactly one, so a retired PMC or a host that names nothing
    # moves nothing
    host = podling.destination_host
    if host is None:
        return None
    candidates = {host.removesuffix(".apache.org")}
    candidates.update(committee.key for committee in await data.committee(mail_domain=host).all())
    # The PMC pass has made every PMC in LDAP a live committee, and unarchived it if need be
    confirmed = [key for key in sorted(candidates - _NOT_DESTINATIONS) if _is_ldap_pmc(key, ldap_projects_by_name)]
    if len(confirmed) != 1:
        return None
    return confirmed[0]


def _is_ldap_pmc(key: str, ldap_projects_by_name: Mapping[str, LDAPProject]) -> bool:
    ldap_project = ldap_projects_by_name.get(key)
    return (ldap_project is not None) and (ldap_project.pmc is True)


async def _notify_admins(message: str, level: sql.NotificationLevel) -> None:
    for asf_uid in sorted(await cache.admins_get_async()):
        await notify.user(asf_uid, message, level, is_admin=True)


async def _notify_graduation(graduation: _Graduation) -> None:
    # Rare enough that an admin should hear of each one, whether or not ATR could act on it
    if graduation.destination is None:
        message = (
            f"Podling {graduation.name} has graduated, but podlings.xml doesn't name a committee for it "
            f"to move to, so its projects are still under {graduation.key}. Move them by hand, then "
            f"archive the {graduation.key} committee."
        )
        level = sql.NotificationLevel.WARNING
    else:
        message = (
            f"Podling {graduation.name} graduated into {graduation.destination}, so its projects "
            f"({', '.join(graduation.moved) or 'none'}) are now under {graduation.destination} and the "
            f"{graduation.key} committee is archived. Its releases stay under incubator/{graduation.key} "
            f"on dist, and its release managers' keys need to be in the {graduation.destination} KEYS file."
        )
        level = sql.NotificationLevel.INFO
    await _notify_admins(message, level)


async def _notify_rename(rename: _Rename) -> None:
    if not rename.refused:
        message = (
            f"Podling {rename.old} is now {rename.new}, so its projects "
            f"({', '.join(rename.moved) or 'none'}) are now under {rename.new} and the {rename.old} "
            f"committee is archived. Its releases stay where they are on dist, and its release "
            f"managers' keys need to be in the {rename.new} KEYS file."
        )
        level = sql.NotificationLevel.INFO
    else:
        message = (
            f"Podling {rename.old} is now {rename.new}, but ATR couldn't move these projects to "
            f"{rename.new}: {'; '.join(rename.refused)}. It will try again at each update, and archive "
            f"the {rename.old} committee once they have all moved."
        )
        level = sql.NotificationLevel.WARNING
    await _notify_admins(message, level)


def _remove_member_release_managers(committee: sql.Committee) -> None:
    # PMC members are release managers implicitly, so their designations are removed
    removed = [uid for uid in committee.release_managers if uid not in committee.committee_members]
    if removed != committee.release_managers:
        committee.release_managers = removed


async def _renamed_podlings(
    data: db.Session, podlings: Sequence[Podling], podling_keys: set[str]
) -> dict[str, Podling]:
    # A podling renamed by changing its resource lists the old one as an alias. Only an alias that
    # is a live podling committee in ATR, and not a podling of its own in podlings.xml, is an old
    # name: the others are PMCs a podling graduated as, or projects a retired one was folded into
    claims: dict[str, list[Podling]] = {}
    for podling in podlings:
        for alias in podling.aliases:
            if alias in podling_keys:
                continue
            old = await data.committee(key=alias).get()
            if (old is None) or (not old.is_podling) or old.is_archived:
                continue
            claims.setdefault(alias, []).append(podling)
    renamed = {}
    for old, claimants in claims.items():
        if len(claimants) > 1:
            log.warning(f"podlings {', '.join(sorted(p.key for p in claimants))} all list {old} as an alias")
            continue
        renamed[old] = claimants[0]
    return renamed


def _retirement_datetime(value: str | None) -> datetime.datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    return parsed.replace(tzinfo=datetime.UTC)


async def _queue_reflect_sync(data: db.Session, committee: sql.Committee) -> None:
    # A new committee starts in reflect mode, so import its SVN KEYS once rather than leaving it empty
    # until the next commit there. Imported here, not at module load: atr.tasks reaches back to this
    # module via the metadata task and would close an import cycle.
    if committee.keys_mode is not sql.KeysMode.REFLECT:
        return
    import atr.tasks as tasks

    await tasks.queue_sync_keys_from_svn(constants.SYSTEM_SERVICE_UID, committee.key, caller_data=data)


async def _update_committees(
    data: db.Session,
    ldap_projects: LDAPProjectsData,
    whimsy_committees_by_name: Mapping[str, WhimsyCommittee],
    committees: dict[str, Committee],
    mailing_lists: MailingListsData | None,
) -> tuple[int, int]:
    added_count = 0
    updated_count = 0

    # First create PMC committees
    for project in ldap_projects.projects:
        name = project.name
        # Skip non-PMC committees
        if project.pmc is not True:
            continue

        # Get or create PMC
        committee = await data.committee(key=name).get()
        if not committee:
            committee = sql.Committee(key=name)
            data.add(committee)
            added_count += 1
            await _queue_reflect_sync(data, committee)
        else:
            updated_count += 1

        committee.committee_members = project.owners
        committee.committers = project.members
        _remove_member_release_managers(committee)
        # We create PMCs for now
        committee.is_podling = False
        whimsy_info = whimsy_committees_by_name.get(name)
        if whimsy_info:
            committee.name = whimsy_info.display_name
            stem = whimsy_info.mail_list
            if re.fullmatch(r"[a-z0-9-]+", stem):
                _update_mail_addresses(committee, f"{stem}.apache.org", mailing_lists)
            else:
                committee.mail_domain = None
        else:
            # With no domain from Whimsy, lists are on <key>.apache.org
            committee.mail_domain = None
        committee_info = committees.get(name)
        if committee_info:
            committee.charter = committee_info.charter

        committee.mark_updated(by=constants.SYSTEM_SERVICE_UID, update_type=sql.UpdateType.BOOTSTRAP)
        updated_count += 1

    return added_count, updated_count


async def _update_graduations(
    data: db.Session, graduated_podlings: Sequence[Podling], ldap_projects_by_name: Mapping[str, LDAPProject]
) -> list[_Graduation]:
    # A podling that graduated as its own project is a PMC in LDAP by now, and the PMC pass has
    # made its committee one too. So a podling committee left over here graduated into another
    # project, and its projects follow it there
    graduations = []
    for podling in graduated_podlings:
        committee = await data.committee(key=podling.key).get()
        if (committee is None) or (not committee.is_podling) or committee.is_archived:
            continue
        podling_ldap = ldap_projects_by_name.get(podling.key)
        # The Incubator can record a graduation before LDAP does, so wait for LDAP
        if (podling_ldap is not None) and (podling_ldap.podling == "current"):
            continue
        if podling.graduated_as_tlp:
            # It became its own project, so it's waiting for LDAP to make it a PMC under its own key
            log.info(f"podling {podling.key} graduated as a TLP, but LDAP doesn't have it as a PMC yet")
            continue
        destination = await _graduation_destination(data, podling, ldap_projects_by_name)
        if destination is None:
            log.warning(f"podling {podling.key} graduated, but not into a committee ATR can move it to")
            graduations.append(_Graduation(key=podling.key, name=podling.display_name, destination=None))
            continue

        projects = await data.project(committee_key=podling.key).all()
        for project in projects:
            project.committee_key = destination
            project.mark_updated(by=constants.SYSTEM_SERVICE_UID, update_type=sql.UpdateType.BOOTSTRAP)
        committee.is_archived = True
        committee.archived = podling.ended
        committee.mark_updated(by=constants.SYSTEM_SERVICE_UID, update_type=sql.UpdateType.BOOTSTRAP)
        moved = tuple(sorted(project.key for project in projects))
        log.info(f"podling {podling.key} graduated into {destination}, so moved {', '.join(moved) or 'nothing'}")
        graduations.append(
            _Graduation(key=podling.key, name=podling.display_name, destination=destination, moved=moved)
        )

    # Moved projects change both committees' pages and the Incubator index
    if any(graduation.destination is not None for graduation in graduations):
        await catalog_site.queue_full_regeneration(data, constants.SYSTEM_SERVICE_UID)
    return graduations


def _update_mail_addresses(committee: sql.Committee, domain: str, mailing_lists: MailingListsData | None) -> None:
    committee.mail_domain = domain
    if mailing_lists is None:
        return
    names = sorted(name for name in mailing_lists.lists.get(domain, {}) if util.receives_release_mail(name))
    committee.mail_addresses = [f"{name}@{domain}" for name in names]


async def _update_mailing_lists(data: db.Session, mailing_lists: MailingListsData | None) -> None:
    # A failed fetch leaves the stored lists alone
    if mailing_lists is None:
        return
    wanted = {(domain.lower(), label.lower()) for domain, labels in mailing_lists.lists.items() for label in labels}
    stored = {(row.domain, row.label): row for row in await data.mailing_list().all()}
    for key in stored.keys() - wanted:
        await data.delete(stored[key])
    for domain, label in sorted(wanted - stored.keys()):
        data.add(sql.MailingList(domain=domain, label=label))


async def _update_people(data: db.Session, people: LDAPPeopleData) -> None:
    # Upsert all ASF accounts eagerly so roster lookups always find a name.
    # Batched to stay under SQLite's bind-parameter limit (~32766).
    rows = [
        {"asfuid": uid, "name": entry.name, "preferences": sql.UserPreferencesEntry()}
        for uid, entry in people.people.items()
    ]
    for i in range(0, len(rows), 5000):
        stmt = sqlite.insert(sql.User).values(rows[i : i + 5000])
        stmt = stmt.on_conflict_do_update(
            index_elements=["asfuid"],
            set_={"name": stmt.excluded.name},
        )
        await data.execute(stmt)


async def _update_podlings(
    data: db.Session,
    current_podlings: Sequence[Podling],
    ldap_projects_by_name: Mapping[str, LDAPProject],
    mailing_lists: MailingListsData | None,
    renamed_to: set[str],
) -> tuple[int, int]:
    added_count = 0
    updated_count = 0

    # Then add PPMCs and their associated project (podlings)
    for podling in current_podlings:
        key = podling.key
        podling_ldap = ldap_projects_by_name.get(key)
        # LDAP marks a graduated podling as a PMC within days of the board resolution, but the
        # Incubator can take months to record it, so LDAP wins and the PMC pass has already run
        if (podling_ldap is not None) and (podling_ldap.pmc is True):
            log.info(f"podling {key} is a PMC in LDAP, so not treating it as a podling")
            continue

        # Get or create PPMC
        ppmc = await data.committee(key=key).get()
        if not ppmc:
            ppmc = sql.Committee(key=key, is_podling=True)
            data.add(ppmc)
            added_count += 1
            await _queue_reflect_sync(data, ppmc)
        else:
            updated_count += 1

        # We create a PPMC
        ppmc.is_podling = True
        _update_mail_addresses(ppmc, f"{key}.apache.org", mailing_lists)
        ppmc.name = podling.display_name
        if podling_ldap is not None:
            ppmc.committee_members = podling_ldap.owners
            ppmc.committers = podling_ldap.members
            _remove_member_release_managers(ppmc)
        else:
            log.warning(f"could not find ldap data for podling {key}")

        ppmc.mark_updated(by=constants.SYSTEM_SERVICE_UID, update_type=sql.UpdateType.BOOTSTRAP)

        # Create the associated podling project, but leave an existing one untouched,
        # so manual or .asf.yaml edits aren't reverted. A renamed podling's project is its old
        # one, renamed into place once the update has committed
        project = await data.project(key=key).get()
        if (not project) and (key not in renamed_to):
            project = sql.Project(key=key, name=f"Apache {podling.display_name}", committee=ppmc)
            data.add(project)
            project.mark_updated(by=constants.SYSTEM_SERVICE_UID, update_type=sql.UpdateType.BOOTSTRAP)
            added_count += 1

    return added_count, updated_count


async def _update_renames(
    renamed: Mapping[str, Podling], ldap_projects_by_name: Mapping[str, LDAPProject]
) -> list[_Rename]:
    renames = []
    for old, podling in sorted(renamed.items()):
        if podling.key not in ldap_projects_by_name:
            # The projects stay with the old committee, whose roster still has access, until LDAP
            # has a group for the new key
            log.info(f"podling {old} was renamed {podling.key}, but LDAP doesn't have {podling.key} yet")
            continue
        renames.append(await _fold_renamed_podling(old, podling))
    return renames


async def _update_retirements(
    data: db.Session,
    current_keys: set[str],
    retired_committees: RetiredCommitteeData,
    retired_podlings: Mapping[str, Podling],
) -> int:
    updated_count = 0
    retired_by_key = {entry.name: entry for entry in retired_committees.retired}

    committees = await data.committee().all()
    for committee in committees:
        if committee.key in current_keys:
            desired = (False, None)
        elif committee.is_podling:
            # Graduated podlings aren't retired here
            podling = retired_podlings.get(committee.key)
            if podling is None:
                continue
            desired = (True, podling.ended)
        else:
            entry = retired_by_key.get(committee.key)
            if entry is None:
                continue
            desired = (True, _retirement_datetime(entry.retired_date))
        if (committee.is_archived, committee.archived) == desired:
            continue
        committee.is_archived, committee.archived = desired
        committee.mark_updated(by=constants.SYSTEM_SERVICE_UID, update_type=sql.UpdateType.BOOTSTRAP)
        updated_count += 1

    return updated_count


async def _update_tooling(
    data: db.Session, ldap_projects_by_name: Mapping[str, LDAPProject], mailing_lists: MailingListsData | None
) -> tuple[int, int]:
    added_count = 0
    updated_count = 0

    # Tooling is not a committee
    # We add a special entry for Tooling, pretending to be a PMC, for debugging and testing
    tooling_committee = await data.committee(key="tooling").get()
    if not tooling_committee:
        tooling_committee = sql.Committee(key="tooling", name="Tooling")
        data.add(tooling_committee)
        tooling_project = sql.Project(key="tooling", name="Apache Tooling", committee=tooling_committee)
        data.add(tooling_project)
        added_count += 1
        await _queue_reflect_sync(data, tooling_committee)
    else:
        updated_count += 1

    additional = config.get().TOOLING_USERS_ADDITIONAL
    if additional:
        extra = set(additional.split(","))
    else:
        extra = set()

    # Update Tooling PMC data
    tooling_ldap = ldap_projects_by_name.get("tooling")
    if tooling_ldap is not None:
        tooling_committee.committee_members = list(set(tooling_ldap.owners) | extra)
        tooling_committee.committers = list(set(tooling_ldap.members) | extra)
    else:
        log.warning("could not find ldap data for tooling committee")
        tooling_committee.committee_members = list(extra)
        tooling_committee.committers = list(extra)
    _remove_member_release_managers(tooling_committee)
    tooling_committee.is_podling = False
    _update_mail_addresses(tooling_committee, "tooling.apache.org", mailing_lists)
    tooling_committee.mark_updated(by=constants.SYSTEM_SERVICE_UID, update_type=sql.UpdateType.BOOTSTRAP)

    return added_count, updated_count
