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

import contextlib
import re
from types import SimpleNamespace

import pytest

import atr.construct as construct
import atr.models.attestable as attestable
import atr.models.safe as safe
import atr.models.sql as sql


@pytest.fixture(autouse=True)
def release_commit_as_the_only_source(monkeypatch):
    """The source of a release here is its commit, without a revision record on disk to read."""

    async def commits(release, _revision_number=None):
        if not release.commit_hash:
            return []
        return [attestable.ArchiveSourceV2(repository="apache/myproject", commit=release.commit_hash)]

    monkeypatch.setattr(construct.source, "commits", commits)


class MockQuery:
    def __init__(self, value: object) -> None:
        self._value = value

    async def demand(self, error: Exception) -> object:
        if self._value is None:
            raise error
        return self._value

    async def all(self) -> object:
        return self._value

    async def get(self) -> object:
        return self._value


class MockDBSession:
    def __init__(self, release: object, revision: object) -> None:
        self._release = release
        self._revision = revision
        self.distributions: list[object] = []

    def distribution(self, **kwargs: object) -> MockQuery:
        return MockQuery(self.distributions)

    def release(self, **kwargs: object) -> MockQuery:
        return MockQuery(self._release)

    def revision(self, **kwargs: object) -> MockQuery:
        return MockQuery(self._revision)


@pytest.mark.asyncio
async def test_announce_release_subject_and_body_does_not_expand_injected_tag(monkeypatch) -> None:
    committee = SimpleNamespace(key="myproject", is_podling=False, display_name="Apache MyProject")
    project = SimpleNamespace(
        short_display_name="Apache MyProject",
        cycle_match=None,
        policy_release_checklist="",
        name="MyProject",
        key="myproject",
        committee_key="myproject",
        policy_download_path_suffix="",
        bug_database="bug_database",
        download_page="download_page",
        homepage="homepage",
        lifecycle_page="lifecycle_page",
        mailing_lists="mailing_lists",
        repositories="repository",
    )
    release = SimpleNamespace(
        key="myproject-1.0.0", committee=committee, project=project, download_path_suffix=None, version="1.0.0"
    )
    revision = SimpleNamespace(number="1", tag="{{YOUR_FULL_NAME}}")

    monkeypatch.setattr(construct.db, "session", _mock_session_factory(MockDBSession(release, revision)))

    _subject, body = await construct.announce_release_subject_and_body(
        "{{PROJECT_NAME}} {{VERSION}}",
        "Tag: {{TAG}}\nName: {{YOUR_FULL_NAME}}",
        construct.AnnounceReleaseOptions(
            asfuid="example",
            fullname="Example User",
            project_key=safe.ProjectKey("myproject"),
            version_key=safe.VersionKey("1.0.0"),
            revision_number=safe.RevisionNumber("1"),
        ),
    )

    tag_line, name_line = body.split("\n")
    assert tag_line == "Tag: {{YOUR_FULL_NAME}}"
    assert name_line == "Name: Example User"


@pytest.mark.asyncio
async def test_announce_release_subject_and_body_uses_podling_canonical_downloads_url(monkeypatch) -> None:
    committee = SimpleNamespace(key="myproject", is_podling=True, display_name="Apache MyProject (podling)")
    project = SimpleNamespace(
        short_display_name="Apache MyProject",
        cycle_match=None,
        policy_release_checklist="",
        name="MyProject",
        key="myproject",
        committee_key="myproject",
        policy_download_path_suffix="",
        bug_database="bug_database",
        download_page="download_page",
        homepage="homepage",
        lifecycle_page="lifecycle_page",
        mailing_lists="mailing_lists",
        repositories="repository",
    )
    release = SimpleNamespace(
        key="myproject-1.0.0",
        committee=committee,
        project=project,
        download_path_suffix="apache-myproject-1.0.0",
        version="1.0.0",
    )
    revision = SimpleNamespace(number="1", tag=None)

    monkeypatch.setattr(construct.db, "session", _mock_session_factory(MockDBSession(release, revision)))

    subject, body = await construct.announce_release_subject_and_body(
        "{{PROJECT_NAME}} {{VERSION}}",
        "{{DOWNLOAD_URL}}",
        construct.AnnounceReleaseOptions(
            asfuid="sbp",
            fullname="Some Body",
            project_key=safe.ProjectKey("myproject"),
            version_key=safe.VersionKey("1.0.0"),
            revision_number=safe.RevisionNumber("1"),
        ),
    )

    assert subject == "Apache MyProject 1.0.0"
    assert body == "https://downloads.apache.org/incubator/myproject/apache-myproject-1.0.0/"


@pytest.mark.asyncio
async def test_announce_release_subject_and_body_uses_top_level_canonical_downloads_url(monkeypatch) -> None:
    committee = SimpleNamespace(key="myproject", is_podling=False, display_name="Apache MyProject")
    project = SimpleNamespace(
        short_display_name="Apache MyProject",
        cycle_match=None,
        policy_release_checklist="",
        name="MyProject",
        key="myproject",
        committee_key="myproject",
        policy_download_path_suffix="",
        bug_database="bug_database",
        download_page="download_page",
        homepage="homepage",
        lifecycle_page="lifecycle_page",
        mailing_lists="mailing_lists",
        repositories="repository",
    )
    release = SimpleNamespace(
        key="myproject-1.0.0", committee=committee, project=project, download_path_suffix=None, version="1.0.0"
    )
    revision = SimpleNamespace(number="1", tag=None)

    monkeypatch.setattr(construct.db, "session", _mock_session_factory(MockDBSession(release, revision)))

    _subject, body = await construct.announce_release_subject_and_body(
        "{{PROJECT_NAME}} {{VERSION}}",
        "{{DOWNLOAD_URL}}",
        construct.AnnounceReleaseOptions(
            asfuid="sbp",
            fullname="Some Body",
            project_key=safe.ProjectKey("myproject"),
            version_key=safe.VersionKey("1.0.0"),
            revision_number=safe.RevisionNumber("1"),
        ),
    )

    assert body == "https://downloads.apache.org/myproject/"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_podling", "expected_url"),
    [
        (False, "https://downloads.apache.org/myproject/KEYS"),
        (True, "https://downloads.apache.org/incubator/myproject/KEYS"),
    ],
)
@pytest.mark.parametrize(
    "template", [sql.Project(key="x").policy_start_vote_default, construct.START_VOTE_EXPEDITED_DEFAULT]
)
async def test_start_vote_subject_and_body_renders_defaults(
    monkeypatch, is_podling: bool, expected_url: str, template: str
) -> None:
    commit_hash = "1a2b3c4d5e6f"
    committee = SimpleNamespace(
        key="myproject",
        is_podling=is_podling,
        display_name="Apache MyProject",
        effective_automatic_vote_resolution=False,
    )
    project = SimpleNamespace(
        short_display_name="Apache MyProject",
        cycle_match=None,
        policy_release_checklist="",
        key="myproject",
        bug_database=None,
        homepage=None,
        repositories=[],
    )
    release = SimpleNamespace(
        key="myproject-1.0.0",
        committee=committee,
        project=project,
        commit_hash=commit_hash,
        effective_vote_mode=sql.VoteMode.TRUSTED,
    )
    revision = SimpleNamespace(number="1", tag=None)

    monkeypatch.setattr(construct.config.get(), "APP_HOST", "atr.example.invalid")
    monkeypatch.setattr(construct.config.get(), "SVN_PUBLISH_URL", "https://svn.example.invalid/repos/dist/atr")
    monkeypatch.setattr(construct.config.get(), "SVN_DIST_PUBLIC_URL", "https://dist.example.invalid/repos/dist/atr")
    monkeypatch.setattr(construct.db, "session", _mock_session_factory(MockDBSession(release, revision)))
    monkeypatch.setattr(construct.util, "as_url", lambda _route, **kw: f"/example/{kw.get('revision_number', '')}")

    _subject, body = await construct.start_vote_subject_and_body(
        "",
        template,
        construct.StartVoteOptions(
            asfuid="sbp",
            fullname="Some Body",
            project_key=safe.ProjectKey("myproject"),
            version_key=safe.VersionKey("1.0.0"),
            revision_number=safe.RevisionNumber("1"),
            vote_duration=72,
        ),
    )

    assert expected_url in body
    assert "https://atr.example.invalid/example/1" in body
    assert "ATR revision 1" in body
    assert "conducted using\nthe Apache Trusted Releases (ATR) platform." in body
    assert "The recorded source commit is:" not in body
    assert f"{expected_url}\n\nPlease review" in body


@pytest.mark.asyncio
async def test_start_vote_body_renders_commit_variables(monkeypatch) -> None:
    commit_hash = "1a2b3c4d5e6f"
    committee = SimpleNamespace(
        key="myproject", is_podling=False, display_name="Apache MyProject", effective_automatic_vote_resolution=False
    )
    project = SimpleNamespace(
        short_display_name="Apache MyProject",
        cycle_match=None,
        policy_release_checklist="",
        key="myproject",
        bug_database=None,
        homepage=None,
        repositories=[],
    )
    release = SimpleNamespace(
        key="myproject-1.0.0",
        committee=committee,
        project=project,
        commit_hash=commit_hash,
        effective_vote_mode=sql.VoteMode.TRUSTED,
    )
    revision = SimpleNamespace(number="1", tag=None)

    monkeypatch.setattr(construct.config.get(), "APP_HOST", "atr.example.invalid")
    monkeypatch.setattr(construct.config.get(), "SVN_PUBLISH_URL", "https://svn.example.invalid/repos/dist/atr")
    monkeypatch.setattr(construct.config.get(), "SVN_DIST_PUBLIC_URL", "https://dist.example.invalid/repos/dist/atr")
    monkeypatch.setattr(construct.db, "session", _mock_session_factory(MockDBSession(release, revision)))
    monkeypatch.setattr(construct.util, "as_url", lambda *_args, **_kwargs: "/example")

    _subject, body = await construct.start_vote_subject_and_body(
        "",
        "{{COMMIT}}{{COMMIT_PARAGRAPH}}",
        construct.StartVoteOptions(
            asfuid="sbp",
            fullname="Some Body",
            project_key=safe.ProjectKey("myproject"),
            version_key=safe.VersionKey("1.0.0"),
            revision_number=safe.RevisionNumber("1"),
            vote_duration=72,
        ),
    )

    assert body == f"{commit_hash}\nThe recorded source commit is:\n\n  {commit_hash}\n"


@pytest.mark.asyncio
async def test_start_vote_body_lists_the_commit_of_each_repository_when_they_differ(monkeypatch) -> None:
    async def commits(_release, _revision_number=None):
        return [
            attestable.ArchiveSourceV2(repository="apache/nuttx", commit="a" * 40),
            attestable.ArchiveSourceV2(repository="apache/nuttx-apps", commit="b" * 40),
        ]

    monkeypatch.setattr(construct.source, "commits", commits)

    _subject, body = await _second_round_start_vote_subject_and_body(monkeypatch, "", "{{COMMIT}}|{{COMMIT_PARAGRAPH}}")

    assert body == f"apache/nuttx {'a' * 40}\napache/nuttx-apps {'b' * 40}|"


@pytest.mark.asyncio
async def test_start_vote_is_refused_when_a_required_variable_has_no_value(monkeypatch) -> None:
    with pytest.raises(construct.NoValueError) as refused:
        await _second_round_start_vote_subject_and_body(
            monkeypatch, "{{TAG}}", "{{STAGING_REPOSITORIES}} {{COMMIT}} {{TAG}}"
        )

    assert refused.value.errorcode == 409
    assert str(refused.value) == (
        "The following template variables have no value to substitute: COMMIT, STAGING_REPOSITORIES, TAG"
    )


@pytest.mark.asyncio
async def test_start_vote_reports_variables_with_no_value_when_asked(monkeypatch) -> None:
    missing: list[str] = []

    subject, body = await _second_round_start_vote_subject_and_body(
        monkeypatch, "Vote {{VERSION}}", "Staged at:\n{{STAGING_REPOSITORIES}}", missing
    )

    assert missing == ["STAGING_REPOSITORIES"]
    assert subject == "Vote 1.0.0"
    assert body == "Staged at:\n"


@pytest.mark.asyncio
async def test_start_vote_inserts_release_notes_without_substituting_variables_in_them(monkeypatch) -> None:
    _subject, body = await _second_round_start_vote_subject_and_body(
        monkeypatch, "", "{{VERSION}}:\n\n{{RELEASE_NOTES}}\n\nThanks", release_notes="Wave 7\r\n  uses {{VERSION}}\r\n"
    )

    assert body == "1.0.0:\n\nWave 7\n  uses {{VERSION}}\n\nThanks"


@pytest.mark.asyncio
@pytest.mark.parametrize("release_notes", ["", " \n"])
async def test_start_vote_is_refused_without_the_release_notes_its_template_uses(
    monkeypatch, release_notes: str
) -> None:
    with pytest.raises(construct.NoValueError, match="no value to substitute: RELEASE_NOTES"):
        await _second_round_start_vote_subject_and_body(
            monkeypatch, "", "{{RELEASE_NOTES}}", release_notes=release_notes
        )


@pytest.mark.asyncio
async def test_start_vote_keeps_the_release_notes_variable_for_the_form(monkeypatch) -> None:
    missing: list[str] = []

    _subject, body = await _second_round_start_vote_subject_and_body(
        monkeypatch, "", "{{VERSION}} {{RELEASE_NOTES}}", missing, release_notes=construct.RELEASE_NOTES_VARIABLE
    )

    assert body == "1.0.0 {{RELEASE_NOTES}}"
    assert missing == []


def test_release_notes_fill_in_a_vote_email_from_the_form() -> None:
    body = construct.vote_body_with_release_notes("Hello,\r\n\r\n{{RELEASE_NOTES}}\r\n\r\nThanks", "Wave 7\r\n")

    assert body == "Hello,\r\n\r\nWave 7\r\n\r\nThanks"


def test_a_vote_email_that_uses_no_release_notes_is_left_as_it_is() -> None:
    assert construct.vote_body_with_release_notes("Hello {{VERSION}}\r\n", "") == "Hello {{VERSION}}\r\n"


@pytest.mark.parametrize(
    ("body", "release_notes", "error"),
    [
        ("Hello {{RELEASE_NOTES}}", " \r\n", "Enter the release notes, or remove"),
        ("Hello", "Wave 7", "The email has no {{RELEASE_NOTES}}"),
    ],
)
def test_release_notes_and_the_vote_email_have_to_match(body: str, release_notes: str, error: str) -> None:
    with pytest.raises(ValueError, match=re.escape(error)):
        construct.vote_body_with_release_notes(body, release_notes)


def test_release_notes_can_be_for_the_second_round_vote_email_only() -> None:
    body = construct.vote_body_with_release_notes("My own email", "Wave 7", "Notes: {{RELEASE_NOTES}}")

    assert body == "My own email"


@pytest.mark.parametrize("body", ["My own email", "{{RELEASE_NOTES}}"])
def test_the_form_asks_for_the_release_notes_that_the_second_round_vote_email_uses(body: str) -> None:
    with pytest.raises(ValueError, match="Enter the release notes, as the second round vote email uses them"):
        construct.vote_body_with_release_notes(body, "", "Notes: {{RELEASE_NOTES}}")


def test_the_form_limits_the_release_notes_in_the_second_round_vote_email() -> None:
    release_notes = "x" * construct.RELEASE_NOTES_MAX_LENGTH

    with pytest.raises(ValueError, match="more than 100,000 characters"):
        construct.vote_body_with_release_notes("{{RELEASE_NOTES}}", release_notes, "{{RELEASE_NOTES}}" * 2)


@pytest.mark.parametrize(("uses", "refused"), [(1, False), (2, True)])
def test_the_form_limits_the_release_notes_in_a_vote_email_in_all(uses: int, refused: bool) -> None:
    body = construct.RELEASE_NOTES_VARIABLE * uses
    release_notes = "x" * construct.RELEASE_NOTES_MAX_LENGTH

    if refused:
        with pytest.raises(ValueError, match="more than 100,000 characters"):
            construct.vote_body_with_release_notes(body, release_notes)
    else:
        assert construct.vote_body_with_release_notes(body, release_notes) == release_notes


@pytest.mark.asyncio
@pytest.mark.parametrize(("uses", "refused"), [(1, False), (2, True)])
async def test_start_vote_limits_the_release_notes_in_the_email_in_all(monkeypatch, uses: int, refused: bool) -> None:
    release_notes = "x" * construct.RELEASE_NOTES_MAX_LENGTH
    build = _second_round_start_vote_subject_and_body(
        monkeypatch, "", construct.RELEASE_NOTES_VARIABLE * uses, release_notes=release_notes
    )

    if refused:
        with pytest.raises(construct.ReleaseNotesTooLongError) as error:
            await build
        assert error.value.errorcode == 400
    else:
        assert (await build)[1] == release_notes


@pytest.mark.asyncio
async def test_a_second_round_vote_email_leaves_out_release_notes_that_are_too_long(monkeypatch) -> None:
    missing: list[str] = []

    _subject, body = await _second_round_start_vote_subject_and_body(
        monkeypatch,
        "",
        "{{VERSION}} {{RELEASE_NOTES}}{{RELEASE_NOTES}}",
        missing,
        release_notes="x" * construct.RELEASE_NOTES_MAX_LENGTH,
    )

    assert body == "1.0.0 "
    assert missing == ["RELEASE_NOTES"]


@pytest.mark.asyncio
async def test_start_vote_needs_no_value_for_a_variable_the_templates_leave_out(monkeypatch) -> None:
    subject, body = await _second_round_start_vote_subject_and_body(
        monkeypatch, "Vote {{VERSION}}", "Commit:{{COMMIT_PARAGRAPH}}"
    )

    assert subject == "Vote 1.0.0"
    assert body == "Commit:"


@pytest.mark.asyncio
async def test_announce_is_refused_when_a_required_variable_has_no_value(monkeypatch) -> None:
    committee = SimpleNamespace(key="myproject", is_podling=False, display_name="Apache MyProject")
    project = SimpleNamespace(
        short_display_name="Apache MyProject",
        cycle_match=None,
        name="MyProject",
        key="myproject",
        committee_key="myproject",
        policy_download_path_suffix="",
        bug_database=None,
        download_page="download_page",
        homepage="homepage",
        lifecycle_page=None,
        mailing_lists=None,
        repositories=["repository"],
    )
    release = SimpleNamespace(
        key="myproject-1.0.0", committee=committee, project=project, download_path_suffix=None, version="1.0.0"
    )
    session = MockDBSession(release, SimpleNamespace(number="1", tag=None))
    monkeypatch.setattr(construct.db, "session", _mock_session_factory(session))

    with pytest.raises(construct.NoValueError, match=r"no value to substitute: TAG$"):
        await construct.announce_release_subject_and_body(
            "{{PROJECT_NAME}} {{VERSION}}",
            "Tag: {{TAG}}\nBugs: {{BUG_DATABASE}}",
            construct.AnnounceReleaseOptions(
                asfuid="example",
                fullname="Example User",
                project_key=safe.ProjectKey("myproject"),
                version_key=safe.VersionKey("1.0.0"),
                revision_number=safe.RevisionNumber("1"),
            ),
        )


@pytest.mark.asyncio
async def test_start_vote_body_lists_staging_repositories(monkeypatch) -> None:
    committee = SimpleNamespace(
        key="myproject", is_podling=False, display_name="Apache MyProject", effective_automatic_vote_resolution=False
    )
    project = SimpleNamespace(
        short_display_name="Apache MyProject",
        cycle_match=None,
        policy_release_checklist="",
        key="myproject",
        bug_database=None,
        homepage=None,
        repositories=[],
    )
    release = SimpleNamespace(
        key="myproject-1.0.0",
        committee=committee,
        project=project,
        commit_hash=None,
        effective_vote_mode=sql.VoteMode.TRUSTED,
    )
    session = MockDBSession(release, SimpleNamespace(number="1", tag=None))
    session.distributions = [
        SimpleNamespace(staging_repository="https://repository.example/maven-2"),
        SimpleNamespace(staging_repository="https://repository.example/maven-1"),
        SimpleNamespace(staging_repository="https://repository.example/maven-2"),
        SimpleNamespace(staging_repository=None),
    ]

    monkeypatch.setattr(construct.config.get(), "APP_HOST", "atr.example.invalid")
    monkeypatch.setattr(construct.config.get(), "SVN_PUBLISH_URL", "https://svn.example.invalid/repos/dist/atr")
    monkeypatch.setattr(construct.config.get(), "SVN_DIST_PUBLIC_URL", "https://dist.example.invalid/repos/dist/atr")
    monkeypatch.setattr(construct.db, "session", _mock_session_factory(session))
    monkeypatch.setattr(construct.util, "as_url", lambda *_args, **_kwargs: "/example")

    _subject, body = await construct.start_vote_subject_and_body(
        "",
        "{{STAGING_REPOSITORIES}}",
        construct.StartVoteOptions(
            asfuid="sbp",
            fullname="Some Body",
            project_key=safe.ProjectKey("myproject"),
            version_key=safe.VersionKey("1.0.0"),
            revision_number=safe.RevisionNumber("1"),
            vote_duration=72,
        ),
    )

    assert body == "https://repository.example/maven-1\nhttps://repository.example/maven-2"


@pytest.mark.asyncio
async def test_start_vote_body_renders_first_round_paragraph_only_where_templated(monkeypatch) -> None:
    default_body = await _second_round_start_vote_body(monkeypatch, sql.Project(key="x").policy_start_vote_default)
    custom_body = await _second_round_start_vote_body(monkeypatch, "Before\n{{FIRST_ROUND_THREAD}}\nAfter")
    omitted_body = await _second_round_start_vote_body(monkeypatch, "Please vote")

    paragraph = "\nThe first round vote thread is archived at:\n\n  https://lists.apache.org/thread/thread-abc\n"
    assert f"/KEYS\n{paragraph}\nPlease review" in default_body
    assert default_body.index(paragraph) < default_body.index("Thanks,")
    assert custom_body == f"Before\n{paragraph}\nAfter"
    assert omitted_body == "Please vote"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vote_mode", "automatic", "instructions"),
    [
        (sql.VoteMode.EMAIL, False, "You can vote on ATR at the URL above, or manually by replying to this email."),
        (sql.VoteMode.TRUSTED, False, "Please vote on ATR at the URL above. Binding votes must be cast in ATR."),
        (
            sql.VoteMode.TRUSTED,
            True,
            "Please vote on ATR at the URL above. Binding votes must be cast in ATR. Cast a non-binding vote in ATR"
            " if you want it included in the automatic decision.",
        ),
    ],
)
async def test_start_vote_body_tells_voters_how_to_vote_in_each_mode(
    monkeypatch, vote_mode: sql.VoteMode, automatic: bool, instructions: str
) -> None:
    template = sql.Project(key="x").policy_start_vote_default

    body = await _second_round_start_vote_body(monkeypatch, template, vote_mode, automatic)

    assert f"\n\n{instructions}\n\nThe vote is open for 72 hours." in body


def test_substitute_does_not_rescan_replacement_values() -> None:
    result = construct._substitute(
        "{{PROJECT_NAME}} {{VERSION}} {{UNKNOWN}}",
        {"PROJECT_NAME": "{{VERSION}}", "VERSION": "1.0.0"},
        "announce_subject",
    )

    assert result == "{{VERSION}} 1.0.0 {{UNKNOWN}}"


def _mock_session_factory(data: MockDBSession):
    @contextlib.asynccontextmanager
    async def _session():
        yield data

    return _session


async def _second_round_start_vote_body(
    monkeypatch, template: str, vote_mode: sql.VoteMode = sql.VoteMode.TRUSTED, automatic: bool = False
) -> str:
    _subject, body = await _second_round_start_vote_subject_and_body(
        monkeypatch, "", template, vote_mode=vote_mode, automatic=automatic
    )
    return body


async def _second_round_start_vote_subject_and_body(
    monkeypatch,
    subject: str,
    template: str,
    missing: list[str] | None = None,
    vote_mode: sql.VoteMode = sql.VoteMode.TRUSTED,
    automatic: bool = False,
    release_notes: str = "",
) -> tuple[str, str]:
    committee = SimpleNamespace(
        key="myproject", is_podling=True, display_name="Apache MyProject", effective_automatic_vote_resolution=automatic
    )
    project = SimpleNamespace(
        short_display_name="Apache MyProject",
        cycle_match=None,
        policy_release_checklist="",
        key="myproject",
        bug_database=None,
        homepage=None,
        repositories=[],
    )
    release = SimpleNamespace(
        key="myproject-1.0.0", committee=committee, project=project, commit_hash=None, effective_vote_mode=vote_mode
    )
    revision = SimpleNamespace(number="1", tag=None)

    monkeypatch.setattr(construct.config.get(), "APP_HOST", "atr.example.invalid")
    monkeypatch.setattr(construct.config.get(), "SVN_PUBLISH_URL", "https://svn.example.invalid/repos/dist/atr")
    monkeypatch.setattr(construct.config.get(), "SVN_DIST_PUBLIC_URL", "https://dist.example.invalid/repos/dist/atr")
    monkeypatch.setattr(construct.db, "session", _mock_session_factory(MockDBSession(release, revision)))
    monkeypatch.setattr(construct.util, "as_url", lambda *_args, **_kwargs: "/example")

    return await construct.start_vote_subject_and_body(
        subject,
        template,
        construct.StartVoteOptions(
            asfuid="sbp",
            fullname="Some Body",
            project_key=safe.ProjectKey("myproject"),
            version_key=safe.VersionKey("1.0.0"),
            revision_number=safe.RevisionNumber("1"),
            vote_duration=72,
            first_round_thread_id="thread-abc",
            release_notes=release_notes,
        ),
        missing,
    )
