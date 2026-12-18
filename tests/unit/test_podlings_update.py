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

import datetime
import unittest.mock as mock

import pytest

import atr.datasources.apache as apache
import atr.models.sql as sql


def _podlings(*podlings: str) -> list[apache.Podling]:
    return apache.parse_podlings("<podlings>" + "".join(podlings) + "</podlings>")


CURRENT = _podlings(
    '<podling name="Amoro" status="current" resource="amoro" />',
    '<podling name="Fesod" status="current" resource="fesod" />',
)
OMID = _podlings(
    '<podling name="Omid" status="graduated" resource="omid" enddate="2019-11-15">'
    '<resolution link="Phoenix Omid" url="https://phoenix.apache.org/omid.html" /></podling>'
)


def _ldap(name: str, pmc: bool, podling: str | None = None) -> apache.LDAPProject:
    entry = {
        "name": name,
        "createTimestamp": "20250919000000Z",
        "modifyTimestamp": "20261119000000Z",
        "member_count": 1,
        "owner_count": 1,
        "members": ["alice"],
        "owners": ["alice"],
    }
    if podling is not None:
        entry["podling"] = podling
    if pmc:
        entry["pmc"] = True
    return apache.LDAPProject.model_validate(entry)


def _data_with(
    committees: dict[str, sql.Committee], projects: dict[str, list[sql.Project]] | None = None
) -> mock.MagicMock:
    def committee(key: str | None = None, mail_domain: str | None = None) -> mock.MagicMock:
        query = mock.MagicMock()
        query.get = mock.AsyncMock(return_value=committees.get(key or ""))
        by_mail = [c for c in committees.values() if (mail_domain is not None) and (c.mail_domain == mail_domain)]
        query.all = mock.AsyncMock(return_value=by_mail)
        return query

    def project(key: str | None = None, committee_key: str | None = None) -> mock.MagicMock:
        query = mock.MagicMock()
        query.get = mock.AsyncMock(return_value=None)
        query.all = mock.AsyncMock(return_value=(projects or {}).get(committee_key or "", []))
        return query

    data = mock.MagicMock()
    data.committee.side_effect = committee
    data.project.side_effect = project
    return data


def _omid_and_phoenix() -> tuple[sql.Committee, sql.Committee, sql.Project]:
    omid = sql.Committee(key="omid", name="Omid", is_podling=True)
    phoenix = sql.Committee(key="phoenix", name="Phoenix", is_podling=False)
    project = sql.Project(key="omid", name="Apache Omid", committee_key="omid")
    return omid, phoenix, project


@pytest.mark.asyncio
async def test_update_podlings_leaves_a_graduated_pmc_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apache, "_queue_reflect_sync", mock.AsyncMock())
    # Fesod is a PMC in LDAP, but podlings.xml still lists it until the Incubator records the graduation
    fesod = sql.Committee(key="fesod", name="Fesod", is_podling=False, committee_members=["alice"])
    amoro = sql.Committee(key="amoro", name="Old name", is_podling=True)
    data = _data_with({"fesod": fesod, "amoro": amoro})
    ldap = {
        "fesod": _ldap("fesod", pmc=True, podling="graduated"),
        "amoro": _ldap("amoro", pmc=False, podling="current"),
    }

    await apache._update_podlings(data, CURRENT, ldap, None, set())

    assert fesod.is_podling is False
    assert fesod.mail_domain is None
    assert amoro.is_podling is True
    assert amoro.name == "Amoro"
    assert amoro.committee_members == ["alice"]
    assert [call.kwargs["key"] for call in data.committee.call_args_list] == ["amoro"]


@pytest.mark.asyncio
async def test_update_podlings_creates_a_new_podling_before_its_ldap_group(monkeypatch: pytest.MonkeyPatch) -> None:
    # The Incubator lists a new podling a few days before infra creates its LDAP group
    reflect = mock.AsyncMock()
    monkeypatch.setattr(apache, "_queue_reflect_sync", reflect)
    data = _data_with({})

    added, updated = await apache._update_podlings(
        data, _podlings('<podling name="Luovell" status="current" resource="luovell" />'), {}, None, set()
    )

    assert (added, updated) == (2, 0)
    committee, project = [call.args[0] for call in data.add.call_args_list]
    assert (committee.key, committee.name, committee.is_podling) == ("luovell", "Luovell", True)
    assert committee.committee_members == []
    assert (project.key, project.name) == ("luovell", "Apache Luovell")
    reflect.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_podlings_leaves_a_renamed_podlings_project_to_the_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    # Hunter's project is renamed otava once the update has committed, so no blank one is made
    monkeypatch.setattr(apache, "_queue_reflect_sync", mock.AsyncMock())
    data = _data_with({})

    added, _ = await apache._update_podlings(
        data, _podlings('<podling name="Otava" status="current" resource="otava" />'), {}, None, {"otava"}
    )

    assert added == 1
    (committee,) = [call.args[0] for call in data.add.call_args_list]
    assert committee.key == "otava"


@pytest.mark.asyncio
async def test_update_graduations_moves_projects_into_the_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    regenerate = mock.AsyncMock()
    monkeypatch.setattr(apache.catalog_site, "queue_full_regeneration", regenerate)
    omid, phoenix, project = _omid_and_phoenix()
    data = _data_with({"omid": omid, "phoenix": phoenix}, {"omid": [project]})
    # Omid's own LDAP group is gone, and Phoenix is a PMC
    ldap = {"phoenix": _ldap("phoenix", pmc=True)}

    graduations = await apache._update_graduations(data, OMID, ldap)

    assert graduations == [apache._Graduation(key="omid", name="Omid", destination="phoenix", moved=("omid",))]
    assert project.committee_key == "phoenix"
    assert omid.is_archived is True
    assert omid.archived == datetime.datetime(2019, 11, 15, tzinfo=datetime.UTC)
    regenerate.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_graduations_waits_for_ldap(monkeypatch: pytest.MonkeyPatch) -> None:
    regenerate = mock.AsyncMock()
    monkeypatch.setattr(apache.catalog_site, "queue_full_regeneration", regenerate)
    omid, phoenix, project = _omid_and_phoenix()
    data = _data_with({"omid": omid, "phoenix": phoenix}, {"omid": [project]})
    # The Incubator recorded the graduation before LDAP did
    ldap = {"omid": _ldap("omid", pmc=False, podling="current"), "phoenix": _ldap("phoenix", pmc=True)}

    graduations = await apache._update_graduations(data, OMID, ldap)

    assert graduations == []
    assert project.committee_key == "omid"
    assert omid.is_archived is False
    regenerate.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_graduations_leaves_an_uncertain_destination_for_an_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    regenerate = mock.AsyncMock()
    monkeypatch.setattr(apache.catalog_site, "queue_full_regeneration", regenerate)
    omid, phoenix, project = _omid_and_phoenix()
    data = _data_with({"omid": omid, "phoenix": phoenix}, {"omid": [project]})
    # Phoenix isn't a PMC in LDAP, so it can't be trusted as the destination
    ldap = {"phoenix": _ldap("phoenix", pmc=False)}

    graduations = await apache._update_graduations(data, OMID, ldap)

    assert graduations == [apache._Graduation(key="omid", name="Omid", destination=None)]
    assert project.committee_key == "omid"
    assert omid.is_archived is False
    regenerate.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_graduations_finds_a_destination_by_mail_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    # HttpComponents' site and lists are on hc.apache.org, which isn't its key
    monkeypatch.setattr(apache.catalog_site, "queue_full_regeneration", mock.AsyncMock())
    podling = sql.Committee(key="hcpodling", is_podling=True)
    httpcomponents = sql.Committee(key="httpcomponents", is_podling=False, mail_domain="hc.apache.org")
    project = sql.Project(key="hcpodling", committee_key="hcpodling")
    data = _data_with({"hcpodling": podling, "httpcomponents": httpcomponents}, {"hcpodling": [project]})
    graduated = _podlings(
        '<podling name="HC Podling" status="graduated" resource="hcpodling" enddate="2026-01-01">'
        '<resolution url="https://hc.apache.org/hcpodling/" /></podling>'
    )

    graduations = await apache._update_graduations(
        data, graduated, {"httpcomponents": _ldap("httpcomponents", pmc=True)}
    )

    assert [g.destination for g in graduations] == ["httpcomponents"]
    assert project.committee_key == "httpcomponents"


@pytest.mark.asyncio
async def test_update_graduations_refuses_a_host_naming_two_pmcs(monkeypatch: pytest.MonkeyPatch) -> None:
    # The host is one PMC's key and another's mail domain, so ATR can't tell which was meant
    monkeypatch.setattr(apache.catalog_site, "queue_full_regeneration", mock.AsyncMock())
    omid, phoenix, project = _omid_and_phoenix()
    other = sql.Committee(key="other", is_podling=False, mail_domain="phoenix.apache.org")
    data = _data_with({"omid": omid, "phoenix": phoenix, "other": other}, {"omid": [project]})
    ldap = {"phoenix": _ldap("phoenix", pmc=True), "other": _ldap("other", pmc=True)}

    graduations = await apache._update_graduations(data, OMID, ldap)

    assert graduations == [apache._Graduation(key="omid", name="Omid", destination=None)]
    assert project.committee_key == "omid"


@pytest.mark.asyncio
@pytest.mark.parametrize(("is_podling", "is_archived"), [(False, False), (True, True)])
async def test_update_graduations_skips_committees_already_dealt_with(
    monkeypatch: pytest.MonkeyPatch, is_podling: bool, is_archived: bool
) -> None:
    # A TLP that graduated under its own key, or a podling that was moved on an earlier run
    monkeypatch.setattr(apache.catalog_site, "queue_full_regeneration", mock.AsyncMock())
    omid = sql.Committee(key="omid", is_podling=is_podling, is_archived=is_archived)
    data = _data_with({"omid": omid})

    graduations = await apache._update_graduations(data, OMID, {"phoenix": _ldap("phoenix", pmc=True)})

    assert graduations == []
    data.project.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("graduation", "level", "wording"),
    [
        (
            apache._Graduation(key="omid", name="Omid", destination="phoenix", moved=("omid",)),
            sql.NotificationLevel.INFO,
            "graduated into phoenix",
        ),
        (
            apache._Graduation(key="omid", name="Omid", destination=None),
            sql.NotificationLevel.WARNING,
            "Move them by hand",
        ),
    ],
)
async def test_notify_graduation_tells_each_admin(
    monkeypatch: pytest.MonkeyPatch, graduation: apache._Graduation, level: sql.NotificationLevel, wording: str
) -> None:
    monkeypatch.setattr(apache.cache, "admins_get_async", mock.AsyncMock(return_value=frozenset({"bob", "alice"})))
    user = mock.AsyncMock()
    monkeypatch.setattr(apache.notify, "user", user)

    await apache._notify_graduation(graduation)

    assert [call.args[0] for call in user.await_args_list] == ["alice", "bob"]
    message = user.await_args_list[0].args[1]
    assert wording in message
    assert user.await_args_list[0].args[2] is level
    assert user.await_args_list[0].kwargs == {"is_admin": True}


@pytest.mark.asyncio
async def test_update_graduations_waits_quietly_for_a_tlp(monkeypatch: pytest.MonkeyPatch) -> None:
    # It graduated as its own project, so LDAP will make it a PMC and there's nothing to move
    monkeypatch.setattr(apache.catalog_site, "queue_full_regeneration", mock.AsyncMock())
    asyncband = sql.Committee(key="asyncband", is_podling=True)
    whimsy = sql.Committee(key="whimsy", is_podling=False)
    data = _data_with({"asyncband": asyncband, "whimsy": whimsy})
    # Even with a URL that names another PMC, such as the board minutes
    graduated = _podlings(
        '<podling name="Asyncband" status="graduated" resource="asyncband" enddate="2026-12-15">'
        '<resolution tlp="true" url="https://whimsy.apache.org/board/minutes/Asyncband.html" /></podling>'
    )

    graduations = await apache._update_graduations(data, graduated, {"whimsy": _ldap("whimsy", pmc=True)})

    assert graduations == []
    assert asyncband.is_archived is False


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["incubator", "attic"])
async def test_update_graduations_never_moves_into_the_incubator_or_attic(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setattr(apache.catalog_site, "queue_full_regeneration", mock.AsyncMock())
    omid = sql.Committee(key="omid", is_podling=True)
    project = sql.Project(key="omid", committee_key="omid")
    data = _data_with({"omid": omid, key: sql.Committee(key=key, is_podling=False)}, {"omid": [project]})
    graduated = _podlings(
        '<podling name="Omid" status="graduated" resource="omid" enddate="2019-11-15">'
        f'<resolution url="https://{key}.apache.org/projects/omid.html" /></podling>'
    )

    graduations = await apache._update_graduations(data, graduated, {key: _ldap(key, pmc=True)})

    assert graduations == [apache._Graduation(key="omid", name="Omid", destination=None)]
    assert project.committee_key == "omid"
