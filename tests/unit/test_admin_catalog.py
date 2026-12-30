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
import pathlib
import re
import types

import pytest

import atr.admin as admin_module
import atr.daylog as daylog
import atr.shared.catalogue_diff as catalogue_diff
import atr.shared.catalogue_rows as catalogue_rows


def _release_row(key: str, project: str, version: str) -> catalogue_rows.ReleaseRow:
    return catalogue_rows.ReleaseRow.model_validate(
        {"key": key, "project_key": project, "version": version, "phase": "release", "created": "2020-01-01"}
    )


async def test_committee_changes_tab_lists_the_past_year_newest_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    now = datetime.datetime.now(datetime.UTC)
    events = [
        (366, {"committee_key": "early", "is_podling": False, "committee_change": "retired"}),
        (364, {"committee_key": "omid", "is_podling": True, "committee_change": "graduated", "destination": "phoenix"}),
        (2, {"committee_key": "hunter", "is_podling": True, "committee_change": "renamed", "destination": "otava"}),
        (1, {"committee_key": "asyncband", "is_podling": True, "committee_change": "graduated", "destination": None}),
        (1, {"committee_key": "unrelated"}),
        (0, {"committee_key": "rya", "is_podling": False, "committee_change": "retired", "asf_uid": "admin"}),
        (0, {"committee_key": "rya", "is_podling": False, "committee_change": "restored", "admin_user_id": "other"}),
    ]
    for days, event in events:
        when = now - datetime.timedelta(days=days)
        record = {
            "event": {"asf_uid": "system"} | event,
            "level": "info",
            "logger": "atr.storage.audit",
            "timestamp": when.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        }
        content = daylog.build([record], when.date(), when.date())[when.date().isoformat()]
        with (tmp_path / f"{when.date()}.jsonl").open("ab") as handle:
            handle.write(content)
    monkeypatch.setattr(admin_module.paths, "get_audit_log_dir", lambda: types.SimpleNamespace(path=tmp_path))

    html = str(await admin_module._catalog_committee_changes_tab())

    rows = [re.findall(r"<td>(.*?)</td>", row) for row in html.split("<tr>")[2:]]
    times = [f"{now - datetime.timedelta(days=days):%Y-%m-%d %H:%M:%S}" for days in (0, 0, 1, 2, 364)]
    assert rows == [
        [times[0], "<code>rya</code>", "PMC restored", "other"],
        [times[1], "<code>rya</code>", "PMC retired", "admin"],
        [times[2], "<code>asyncband</code>", "Podling graduated as a PMC", "system"],
        [times[3], "<code>hunter</code>", "Podling renamed to <code>otava</code>", "system"],
        [times[4], "<code>omid</code>", "Podling graduated and joined the <code>phoenix</code> PMC", "system"],
    ]


def test_import_preview_lists_conflicts_and_repoints() -> None:
    diff = catalogue_diff.CatalogueDiff(
        release_repoints=[
            catalogue_diff.ReleaseRepoint(
                key="alpha-one-4.0.0",
                from_project="alpha-one",
                to_project="alpha-two",
                row=_release_row("alpha-one-4.0.0", "alpha-two", "4.0.0"),
            )
        ],
        conflicts=[catalogue_diff.Conflict(table="artifacts", key="c.tar.gz", reason="unresolvable identity")],
    )
    html = str(admin_module._catalog_import_preview(diff))
    assert "unresolvable identity" in html
    assert "alpha-one-4.0.0 to alpha-two" in html


def test_import_preview_warns_about_deletions_and_empty_levels() -> None:
    diff = catalogue_diff.CatalogueDiff(
        release_deletions=["alpha-one-1.0.0"],
        artifact_deletions=[("alpha-one", "1.0.0", "a.tar.gz")],
        warnings=["artifacts.csv was not uploaded, so 1 artifacts will be deleted and not restored."],
    )
    html = str(admin_module._catalog_import_preview(diff))
    assert "artifacts.csv was not uploaded" in html
    assert "release alpha-one-1.0.0" in html
    assert "anything unspecified to be deleted" in html


def test_location_badges_read_head_statuses() -> None:
    # A 2xx is ok, a 404 is the file missing, anything else is shown as is, and no answer is unknown
    assert "ok" in str(admin_module._catalog_location_badge(200))
    assert "missing" in str(admin_module._catalog_location_badge(404))
    assert "HTTP 403" in str(admin_module._catalog_location_badge(403))
    assert "no answer" in str(admin_module._catalog_location_badge(None))
    assert admin_module._catalog_location_ok(302) is False
    assert admin_module._catalog_location_ok(204) is True
