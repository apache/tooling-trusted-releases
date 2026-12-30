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
import functools
import types
import unittest.mock as mock
from types import SimpleNamespace

import pytest

import atr.construct as construct
import atr.get.voting as get_voting
import atr.models.safe as safe
import atr.models.sql as sql
import atr.post.voting as post_voting
import atr.shared.voting as shared_voting

_PROJECT = safe.ProjectKey("example")
_VERSION = safe.VersionKey("1.0.0")


@pytest.mark.asyncio
async def test_the_page_keeps_the_variable_in_the_email(monkeypatch: pytest.MonkeyPatch) -> None:
    build = _patch_page(monkeypatch, get_voting)
    monkeypatch.setattr(get_voting, "_render_page", mock.AsyncMock(return_value="page"))
    monkeypatch.setattr(get_voting, "_default_download_path_suffix", mock.AsyncMock(return_value=None))
    monkeypatch.setattr(get_voting.sessions, "form_error_pop", mock.AsyncMock(return_value={}))
    monkeypatch.setattr(get_voting.util, "submitted_concerns_from_flash", lambda _data: [])
    monkeypatch.setattr(get_voting.user, "is_committee_member", lambda *_args: False)
    monkeypatch.setattr(get_voting.quart, "request", SimpleNamespace(path="/voting/example/1.0.0"))
    monkeypatch.setattr(get_voting.template, "blank", mock.AsyncMock(return_value="page"))

    await _handler(get_voting.selected)(_session(), "voting", _PROJECT, _VERSION)

    assert build.await_args.args[2].release_notes == "{{RELEASE_NOTES}}"


@pytest.mark.asyncio
async def test_the_preview_keeps_the_variable_in_the_email(monkeypatch: pytest.MonkeyPatch) -> None:
    build = _patch_page(monkeypatch, post_voting)
    session = _session()
    session.release = mock.AsyncMock(return_value=_release())
    preview = SimpleNamespace(
        vote_mode=sql.VoteMode.EMAIL, rendered_revision=safe.RevisionNumber("00001"), vote_duration=72
    )

    await _handler(post_voting.body_preview)(session, "voting/body/preview", _PROJECT, _VERSION, preview)

    assert build.await_args.args[2].release_notes == "{{RELEASE_NOTES}}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "shown"), [("Hello\n{{RELEASE_NOTES}}", True), ("Hello", False)])
async def test_the_page_asks_for_release_notes_only_if_the_email_uses_them(
    monkeypatch: pytest.MonkeyPatch, body: str, shown: bool
) -> None:
    _page, rendered = await _render(monkeypatch, body, {}, expedited=True)

    assert ("release_notes" not in rendered["skip"]) is shown


@pytest.mark.asyncio
@pytest.mark.parametrize("expedited", [False, True])
@pytest.mark.parametrize("name", ["body", "!body"])
async def test_the_page_keeps_an_edited_email_after_a_refusal(
    monkeypatch: pytest.MonkeyPatch, name: str, expedited: bool
) -> None:
    flash_data = {name: {"original": "My own email"}, "release_notes": {"original": "Wave 7", "msg": "Refused"}}

    page, rendered = await _render(monkeypatch, "Hello\n{{RELEASE_NOTES}}", flash_data, expedited)

    email = str(rendered["custom"]["body"])
    assert ">My own email</textarea>" in email
    assert "Hello" not in email
    # The box stays, though the edited email has no variable, and the script can go back to the template
    assert "release_notes" not in rendered["skip"]
    assert 'data-pristine-body="Hello\n{{RELEASE_NOTES}}"' in str(page)


@pytest.mark.asyncio
@pytest.mark.parametrize("expedited", [False, True])
async def test_sending_the_form_fills_in_the_release_notes(monkeypatch: pytest.MonkeyPatch, expedited: bool) -> None:
    session = _session()
    start = _patch_send(monkeypatch, expedited)

    await _handler(post_voting.selected)(
        session, "voting", _PROJECT, _VERSION, _form("Hello\n{{RELEASE_NOTES}}\nThanks", "Wave 7\r\n")
    )

    session.form_error.assert_not_awaited()
    assert start.await_args.args[5] == "Hello\nWave 7\nThanks"
    assert start.await_args.kwargs["release_notes"] == "Wave 7"


@pytest.mark.asyncio
async def test_sending_the_form_without_the_release_notes_it_needs_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _session()
    start = _patch_send(monkeypatch, expedited=False)

    await _handler(post_voting.selected)(session, "voting", _PROJECT, _VERSION, _form("{{RELEASE_NOTES}}", ""))

    start.assert_not_awaited()
    session.form_error.assert_awaited_once()
    assert session.form_error.await_args.args[0] == "release_notes"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_podling", "podling_thread_id", "accepted"),
    [(True, None, True), (True, "thread", False), (False, None, False)],
)
async def test_release_notes_for_the_second_round_only_are_accepted(
    monkeypatch: pytest.MonkeyPatch, is_podling: bool, podling_thread_id: str | None, accepted: bool
) -> None:
    session = _session()
    start = _patch_send(monkeypatch, expedited=False)
    release = _release()
    release.committee.is_podling = is_podling
    release.podling_thread_id = podling_thread_id
    monkeypatch.setattr(
        post_voting.interaction,
        "release_ready_to_start_vote",
        mock.AsyncMock(return_value=(release, release.committee)),
    )
    template = construct.ResolvedTemplate("{{RELEASE_NOTES}}")
    monkeypatch.setattr(post_voting.construct, "resolve_template", mock.AsyncMock(return_value=template))

    await _handler(post_voting.selected)(session, "voting", _PROJECT, _VERSION, _form("My own email", "Wave 7"))

    if accepted:
        session.form_error.assert_not_awaited()
        assert start.await_args.args[5] == "My own email"
        assert start.await_args.kwargs["release_notes"] == "Wave 7"
    else:
        start.assert_not_awaited()
        assert session.form_error.await_args.args[0] == "release_notes"


def _form(body: str, release_notes: str) -> shared_voting.StartVotingForm:
    return shared_voting.StartVotingForm.model_validate(
        {
            "csrf_token": "x",
            "email_to": "dev@example.apache.org",
            "vote_duration": 72,
            "subject": "Vote",
            "subject_template_hash": construct.template_hash("Vote"),
            "body": body,
            "release_notes": release_notes,
            "vote_mode": "email",
            "vote_resolution": "manual",
            "rendered_revision": "00001",
        }
    )


def _handler(route):
    """The function that a route decorator was applied to, which the layers around it hold in closures."""
    pending = [route]
    while pending:
        layer = pending.pop()
        if isinstance(layer, functools.partial):
            pending.extend([layer.func, *layer.args, *layer.keywords.values()])
        elif isinstance(layer, types.FunctionType):
            if layer.__module__ in (get_voting.__name__, post_voting.__name__):
                return layer
            pending.extend(cell.cell_contents for cell in layer.__closure__ or ())
    raise AssertionError("Could not find the wrapped handler")


def _patch_page(monkeypatch: pytest.MonkeyPatch, module) -> mock.AsyncMock:
    """Stands in for what a handler reads, and returns the mock that builds the email."""

    @contextlib.asynccontextmanager
    async def context(*_args, **_kwargs):
        yield mock.MagicMock()

    settings = SimpleNamespace(policy_min_hours=72)
    build = mock.AsyncMock(return_value=("Vote", "Body"))
    monkeypatch.setattr(module.db, "session", context)
    monkeypatch.setattr(module.storage, "read", context)
    monkeypatch.setattr(
        module.interaction,
        "release_ready_to_start_vote",
        mock.AsyncMock(return_value=(_release(), _release().committee)),
    )
    monkeypatch.setattr(module.interaction, "release_settings", mock.AsyncMock(return_value=settings))
    monkeypatch.setattr(module.interaction, "committee_dev_lists", mock.AsyncMock(return_value=[]))
    monkeypatch.setattr(
        module.util, "permitted_podling_first_round_recipients", lambda *_args, **_kwargs: ["dev@example.apache.org"]
    )
    monkeypatch.setattr(module.shared.voting, "concern_groups_for_release", mock.AsyncMock(return_value=[]))
    monkeypatch.setattr(module.construct, "start_vote_subject_default", mock.AsyncMock(return_value="Vote"))
    monkeypatch.setattr(
        module.construct, "resolve_template", mock.AsyncMock(return_value=construct.ResolvedTemplate("Body"))
    )
    monkeypatch.setattr(module.construct, "start_vote_subject_and_body", build)
    return build


def _patch_send(monkeypatch: pytest.MonkeyPatch, expedited: bool) -> mock.AsyncMock:
    _patch_page(monkeypatch, post_voting)
    release = _release(expedited=expedited)
    monkeypatch.setattr(
        post_voting.interaction,
        "release_ready_to_start_vote",
        mock.AsyncMock(return_value=(release, release.committee)),
    )
    start = mock.AsyncMock()

    @contextlib.asynccontextmanager
    async def write(*_args, **_kwargs):
        yield SimpleNamespace(vote=SimpleNamespace(start=start))

    monkeypatch.setattr(post_voting.storage, "write_as_project_release_manager", write)
    return start


def _release(expedited: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        expedited=expedited,
        effective_vote_mode=sql.VoteMode.EMAIL,
        committee=SimpleNamespace(
            is_podling=False, list_domain="example.apache.org", effective_automatic_vote_resolution=False
        ),
        podling_thread_id=None,
        project=SimpleNamespace(key="example", short_display_name="Example"),
        short_display_name="Example 1.0.0",
        version="1.0.0",
        safe_version_key=_VERSION,
        safe_latest_revision_number=safe.RevisionNumber("00001"),
    )


async def _render(monkeypatch: pytest.MonkeyPatch, body: str, flash_data: dict, expedited: bool):
    """The start vote page, and what its form was rendered with."""
    render = mock.AsyncMock(return_value="form")
    settings = SimpleNamespace(policy_recipients=lambda _action: (None, [], []))
    monkeypatch.setattr(get_voting.form, "render", render)
    monkeypatch.setattr(get_voting.interaction, "release_settings", mock.AsyncMock(return_value=settings))
    monkeypatch.setattr(get_voting.util, "as_url", lambda *_args, **_kwargs: "/example")
    monkeypatch.setattr(get_voting.render, "publish_location_note_for_release", lambda *_args: None)
    monkeypatch.setattr(get_voting.construct, "publish_location_for_release", mock.AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(get_voting.construct, "publish_location_directory", lambda _committee: "")
    monkeypatch.setattr(get_voting.render, "archived_project_banner", lambda *_args: None)

    page = await get_voting._render_page(
        release=_release(expedited=expedited),
        revision_number="00001",
        permitted_recipients=["dev@example.apache.org"],
        second_round_recipients=[],
        podling_vote_round=None,
        default_subject="Vote",
        subject_template_hash="hash",
        default_body=body,
        template_warning=None,
        min_hours=72,
        vote_mode=sql.VoteMode.TRUSTED,
        automatic_vote_resolution=False,
        asf_uid="user",
        concern_groups=[],
        submitted_concerns=[],
        flash_data=flash_data,
        publish_eligible=False,
        default_download_path_suffix=None,
        expedited=expedited,
    )
    return page, render.await_args.kwargs


def _session() -> SimpleNamespace:
    return SimpleNamespace(
        uid="user",
        fullname="Example User",
        prevent_confusing_ui_display=mock.AsyncMock(),
        form_error=mock.AsyncMock(return_value="error"),
        redirect=mock.AsyncMock(return_value="redirect"),
    )
