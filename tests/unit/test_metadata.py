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

import pathlib

import dulwich.porcelain
import dulwich.repo
import markupsafe
import pytest

import atr.catalog_site as catalog_site
import atr.metadata as metadata


def test_footer_names_the_commit_its_date_and_the_branch() -> None:
    commit = "a560ba81426eb03e34d0ce042707ff371c23169c"

    html = catalog_site._ENVIRONMENT.get_template("includes/footer.html").render(
        branch="production", commit=commit, commit_date="2026-12-29 10:15:23 UTC"
    )

    assert f"/commit/{commit}" in html
    text = markupsafe.Markup(html).striptags()
    assert f"This is ATR {commit} (2026-12-29 10:15:23 UTC), from branch production." in text


def test_version_from_git_has_the_full_commit_its_utc_date_and_the_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    with dulwich.repo.Repo.init(tmp_path, default_branch=b"production") as repo:
        commit = dulwich.porcelain.commit(
            repo,
            message=b"Example",
            author=b"Example <example@example.org>",
            committer=b"Example <example@example.org>",
            commit_timestamp=1798539323,
            commit_timezone=3600,
            sign=False,
        ).decode()
    monkeypatch.setattr(metadata, "__file__", str(tmp_path / "atr" / "metadata.py"))

    result = metadata._get_version_from_git()

    assert result is not None
    version, *source = result
    assert version.endswith(f"-{commit[:8]}")
    assert source == [commit, "2026-12-29 10:15:23 UTC", "production"]
