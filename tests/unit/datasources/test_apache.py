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

import json
import os
from typing import Any

import defusedxml
import pytest

from atr.datasources.apache import (
    GroupsData,
    LDAPProjectsData,
    RetiredCommitteeData,
    WhimsyCommitteeData,
    parse_podlings,
)


def test_committee_data_model():
    committees = WhimsyCommitteeData.model_validate(_load_test_data("committees"))

    assert committees is not None
    assert committees.pmc_count == 1

    tooling = committees.committees[0]
    assert tooling.name == "tooling"
    assert len(tooling.roster) == 3
    assert "tn" in map(lambda x: x.id, tooling.roster)

    assert len(tooling.chair) == 1
    assert "wave" in map(lambda x: x.id, tooling.chair)


def test_groups_data_model():
    groups = GroupsData.model_validate(_load_test_data("groups"))

    assert len(groups) == 2
    assert groups.get("accumulo") is not None
    assert groups.get("accumulo-pmc") is not None


def test_ldap_projects_data_model():
    projects = LDAPProjectsData.model_validate(_load_test_data("ldap_projects"))

    assert projects is not None
    assert projects.project_count == 1
    assert projects.projects[0].name == "tooling"


def test_parse_podlings():
    with open(os.path.join(os.path.dirname(__file__), "testdata", "podlings.xml"), "rb") as f:
        podlings = parse_podlings(f.read())

    assert [(p.key, p.display_name, p.status, p.enddate) for p in podlings] == [
        ("amoro", "Amoro", "current", None),
        ("climate", "Open Climate Workbench", "current", None),
        ("hivemall", "Hivemall", "retired", "2022-09-01"),
        ("omid", "Omid", "graduated", "2019-11-15"),
        ("asyncband", "Asyncband", "graduated", "2026-12-15"),
    ]
    destinations = {p.key: p.destination_host for p in podlings}
    assert destinations["omid"] == "phoenix.apache.org"
    # Graduating as its own project names no other committee
    assert destinations["asyncband"] is None


def test_parse_podlings_skips_bad_podlings():
    content = _podlings_xml(
        '<podling name="Amoro" status="current" resource="amoro" />',
        '<podling name="No Resource" status="current" />',
        '<podling name="Blank" status="current" resource="  " />',
        '<podling name="Odd" status="dormant" resource="odd" />',
        '<podling name="Undated" status="retired" resource="undated" startdate="2010-01-01" />',
        '<podling name="Bad Date" status="graduated" resource="baddate" enddate="2011-13-45" />',
        '<podling name=" KIE " status="current" resource=" KIE " />',
    )

    podlings = parse_podlings(content)

    assert [(p.key, p.display_name) for p in podlings] == [("amoro", "Amoro"), ("kie", "KIE")]


def test_parse_podlings_refuses_another_root():
    with pytest.raises(ValueError, match=r"Expected podlings\.xml to have a podlings root"):
        parse_podlings('<projects><podling name="Amoro" status="current" resource="amoro" /></projects>')


def test_parse_podlings_refuses_entities():
    # Parsed with defusedxml, so an entity declaration fails the whole file
    content = _podlings_xml('<podling name="&a;" status="current" resource="a" />')
    content = f'<!DOCTYPE podlings [<!ENTITY a "aaaa">]>{content}'

    with pytest.raises(defusedxml.EntitiesForbidden):
        parse_podlings(content)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://phoenix.apache.org/omid.html", "phoenix.apache.org"),
        ("http://ant.apache.org/ivy/", "ant.apache.org"),
        (" https://commons.apache.org/rdf ", "commons.apache.org"),
        ("https://HC.Apache.org/", "hc.apache.org"),
        ("https://apache.org/foo", None),
        ("https://lucene.apache.org.example.com/", None),
        ("https://phoenix.example.org/", None),
        ("not a url", None),
    ],
)
def test_podling_destination_host(url: str, expected: str | None):
    content = _podlings_xml(
        f'<podling name="P" status="graduated" resource="p" enddate="2019-11-15"><resolution url="{url}" /></podling>'
    )

    assert parse_podlings(content)[0].destination_host == expected


def test_retired_committee_data_model():
    retired_committees = RetiredCommitteeData.model_validate(_load_test_data("retired_committees"))

    assert retired_committees is not None
    assert retired_committees.retired_count == 1

    pmc = retired_committees.retired[0]
    assert pmc.name == "abdera"
    assert pmc.retired_date == "2017-03-06"


def _load_test_data(name: str) -> Any:
    with open(os.path.join(os.path.dirname(__file__), "testdata", f"{name}.json")) as f:
        return json.load(f)


def _podlings_xml(*podlings: str) -> str:
    return "<podlings>" + "".join(podlings) + "</podlings>"
