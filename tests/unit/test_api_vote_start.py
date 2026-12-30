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
import types
import unittest.mock as mock
from types import SimpleNamespace

import pydantic
import pytest
import werkzeug.exceptions as exceptions

import atr.api as api
import atr.construct as construct
import atr.models as models
import atr.models.safe as safe


@pytest.mark.parametrize("vote_duration", [None, 0, 72, 168])
def test_vote_start_args_accepts_valid_vote_duration(vote_duration: int | None) -> None:
    assert _args(vote_duration=vote_duration).vote_duration == vote_duration


@pytest.mark.parametrize("vote_duration", [-(10**100), -1, 1, 71, 169, 10**100])
def test_vote_start_args_rejects_invalid_vote_duration(vote_duration: int) -> None:
    with pytest.raises(pydantic.ValidationError, match="between 72 and 168"):
        _args(vote_duration=vote_duration)


@pytest.mark.asyncio
async def test_vote_start_expedited_release_uses_expedited_template(monkeypatch) -> None:
    calls = _patch_rendering(monkeypatch)

    subject, body, fullname = await api._vote_start_subject_and_body(
        _args(subject="Custom subject"), _release(expedited=True), "user", safe.RevisionNumber("00001"), 72
    )

    assert (subject, body, fullname) == ("Custom subject", "RENDERED BODY", "Example User")
    assert calls["subject"] == ""
    assert calls["body"] == construct.START_VOTE_EXPEDITED_DEFAULT
    assert calls["options"].vote_duration == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("created_by", "made_by_workflow", "refusal"),
    [
        pytest.param("user", False, None, id="own-upload"),
        pytest.param("other", False, "created by somebody else", id="somebody-else"),
        pytest.param("user", True, "uploaded by a GitHub workflow", id="workflow-under-own-name"),
    ],
)
async def test_vote_start_implicit_revision_has_to_be_the_callers_own_upload(
    monkeypatch, created_by: str, made_by_workflow: bool, refusal: str | None
) -> None:
    made = mock.AsyncMock(return_value=made_by_workflow)
    monkeypatch.setattr(api.attestable, "revision_made_by_workflow", made)
    db_data = mock.MagicMock()
    db_data.revision.return_value.demand = mock.AsyncMock(return_value=SimpleNamespace(asfuid=created_by))
    release = SimpleNamespace(
        key="example-1.0.0",
        safe_project_key=safe.ProjectKey("example"),
        safe_version_key=safe.VersionKey("1.0.0"),
    )
    revision = safe.RevisionNumber("00002")

    if refusal is None:
        await api._vote_start_implicit_revision(db_data, release, revision, "user")
        made.assert_awaited_once_with(release.safe_project_key, release.safe_version_key, revision)
        return
    with pytest.raises(exceptions.Conflict, match=refusal):
        await api._vote_start_implicit_revision(db_data, release, revision, "user")


@pytest.mark.asyncio
async def test_vote_start_omitted_subject_and_body_render_policy_templates(monkeypatch) -> None:
    calls = _patch_rendering(monkeypatch)

    subject, body, fullname = await api._vote_start_subject_and_body(
        _args(), _release(), "user", safe.RevisionNumber("00001"), 72
    )

    assert (subject, body, fullname) == ("RENDERED SUBJECT", "RENDERED BODY", "Example User")
    assert calls["subject"] == "[VOTE] {{PROJECT_NAME}} {{VERSION}}"
    assert calls["body"] == "Body {{VERSION}}"
    assert calls["options"].revision_number == safe.RevisionNumber("00001")
    assert calls["options"].vote_duration == 72
    assert calls["options"].fullname == "Example User"


@pytest.mark.asyncio
async def test_vote_start_renders_the_template_with_the_release_notes(monkeypatch) -> None:
    calls = _patch_rendering(monkeypatch)

    await api._vote_start_subject_and_body(
        _args(release_notes="Wave 7"),
        _release(template="{{RELEASE_NOTES}}"),
        "user",
        safe.RevisionNumber("00001"),
        72,
    )

    assert calls["options"].release_notes == "Wave 7"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "template", "podling_first_round", "expedited", "refused"),
    [
        pytest.param(None, "Hello", False, False, True, id="template-without-variable"),
        pytest.param(None, "{{RELEASE_NOTES}}", False, True, True, id="expedited-template"),
        pytest.param("Custom", "{{RELEASE_NOTES}}", False, False, True, id="own-body"),
        pytest.param("Custom", "{{RELEASE_NOTES}}", True, False, False, id="own-body-podling-second-round"),
        pytest.param("Custom", "Hello", True, False, True, id="own-body-podling-second-round-without-variable"),
    ],
)
async def test_vote_start_refuses_release_notes_that_no_email_would_have(
    monkeypatch, body: str | None, template: str, podling_first_round: bool, expedited: bool, refused: bool
) -> None:
    _patch_rendering(monkeypatch)
    release = _release(expedited=expedited, template=template, is_podling=podling_first_round)
    start = api._vote_start_subject_and_body(
        _args(subject="Vote", body=body, release_notes="Wave 7"), release, "user", safe.RevisionNumber("00001"), 72
    )

    if refused:
        with pytest.raises(exceptions.BadRequest, match="RELEASE_NOTES"):
            await start
    else:
        assert (await start)[1] == body


@pytest.mark.asyncio
@pytest.mark.parametrize(("release_notes", "passed_on"), [("Wave 7", "Wave 7"), (None, "")])
async def test_vote_start_passes_the_release_notes_on_to_the_vote(
    monkeypatch, release_notes: str | None, passed_on: str
) -> None:
    release = mock.MagicMock(expedited=False)
    release.committee.is_podling = False
    release.safe_latest_revision_number = safe.RevisionNumber("00001")
    db_data = mock.MagicMock()
    db_data.release.return_value.get = mock.AsyncMock(return_value=release)
    monkeypatch.setattr(api.user, "embargo_denies", lambda *_args, **_kwargs: False)
    start = mock.AsyncMock(side_effect=api.storage.AccessError("Stop here", status=409))

    @contextlib.asynccontextmanager
    async def session():
        yield db_data

    @contextlib.asynccontextmanager
    async def write(*_args):
        yield SimpleNamespace(vote=SimpleNamespace(start=start))

    monkeypatch.setattr(api, "_jwt_asf_uid", lambda: "user")
    monkeypatch.setattr(api, "_vote_start_subject_and_body", mock.AsyncMock(return_value=("Vote", "Body", "User")))
    monkeypatch.setattr(api.db, "session", session)
    monkeypatch.setattr(api.storage, "write_as_project_release_manager", write)
    monkeypatch.setattr(api.interaction, "committee_dev_lists", mock.AsyncMock(return_value=[]))
    monkeypatch.setattr(api.interaction, "release_settings", mock.AsyncMock())
    monkeypatch.setattr(construct, "effective_download_path_suffix", mock.AsyncMock(return_value=None))
    monkeypatch.setattr(
        api.util, "permitted_podling_first_round_recipients", lambda *_args, **_kwargs: ["dev@example.apache.org"]
    )
    args = _args(vote_duration=72, release_notes=release_notes)
    args.revision = safe.RevisionNumber("00001")

    with pytest.raises(exceptions.Conflict):
        await _handler(api.vote_start)("vote/start", args)

    assert start.await_args.kwargs["release_notes"] == passed_on


@pytest.mark.asyncio
async def test_vote_start_supplied_subject_and_body_pass_through(monkeypatch) -> None:
    calls = _patch_rendering(monkeypatch)

    subject, body, fullname = await api._vote_start_subject_and_body(
        _args(subject="Custom subject", body="Custom body"), _release(), "user", safe.RevisionNumber("00001"), 72
    )

    assert (subject, body, fullname) == ("Custom subject", "Custom body", "Example User")
    assert calls == {}


def _args(
    subject: str | None = None,
    body: str | None = None,
    vote_duration: int | None = None,
    release_notes: str | None = None,
) -> models.api.VoteStartArgs:
    return models.api.VoteStartArgs(
        project=safe.ProjectKey("example"),
        version=safe.VersionKey("1.0.0"),
        email_to="dev@example.apache.org",
        vote_duration=vote_duration,
        subject=subject,
        body=body,
        release_notes=release_notes,
    )


def _handler(route):
    """The function that the route decorators were applied to, which the layers around it hold in closures."""
    pending = [route]
    while pending:
        layer = pending.pop()
        if isinstance(layer, types.FunctionType):
            if layer.__module__ == api.__name__:
                return layer
            pending.extend(cell.cell_contents for cell in layer.__closure__ or ())
    raise AssertionError("Could not find the wrapped handler")


def _patch_rendering(monkeypatch: pytest.MonkeyPatch) -> dict:
    calls: dict = {}

    async def fake_render(subject: str, body: str, options: construct.StartVoteOptions) -> tuple[str, str]:
        calls["subject"] = subject
        calls["body"] = body
        calls["options"] = options
        return "RENDERED SUBJECT", "RENDERED BODY"

    async def fake_fullname(asf_uid: str) -> str:
        return "Example User"

    monkeypatch.setattr(api, "_ldap_fullname", fake_fullname)
    monkeypatch.setattr(construct, "start_vote_subject_and_body", fake_render)
    return calls


def _release(expedited: bool = False, template: str = "Body {{VERSION}}", is_podling: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        expedited=expedited,
        committee=SimpleNamespace(is_podling=is_podling),
        podling_thread_id=None,
        project=SimpleNamespace(
            policy_start_vote_subject="[VOTE] {{PROJECT_NAME}} {{VERSION}}",
            policy_start_vote_template=template,
            policy_start_vote_template_url="",
        ),
    )
