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

from __future__ import annotations

import dataclasses
import urllib.parse
from typing import TYPE_CHECKING, Any, Final, NamedTuple, Protocol, TypeVar

import markupsafe
import pydantic_core
import quart
import werkzeug.datastructures.headers

import atr.config as config
import atr.db as db
import atr.errors as errors
import atr.form as form
import atr.htm as htm
import atr.models.safe as safe
import atr.models.sql as sql
import atr.sessions as sessions
import atr.user as user
import atr.util as util

if TYPE_CHECKING:
    from collections.abc import Awaitable, Sequence

    import pydantic
    import werkzeug.wrappers.response as response


R = TypeVar("R", covariant=True)

type WerkzeugResponse = response.Response
type QuartResponse = quart.Response
type Response = WerkzeugResponse | QuartResponse


class CommitterRouteFunction(Protocol[R]):
    """Protocol for @committer_get decorated functions."""

    __name__: str
    __doc__: str | None

    def __call__(self, session: Committer, *args: Any, **kwargs: Any) -> Awaitable[R]: ...


class Committer:
    """Session with extra information about committers."""

    def __init__(self, web_session: sql.UserSession) -> None:
        self.__form_cls: type[form.Form] | None = None
        self.__form_data: dict[str, Any] | None = None
        self.__projects: list[sql.Project] | None = None
        self.session = web_session

    @property
    def asf_uid(self) -> str:
        return self.session.uid

    def __getattr__(self, name: str) -> Any:
        # TODO: Not type safe, should subclass properly if possible
        # For example, we can access session.no_such_attr and the type checkers won't notice
        return getattr(self.session, name)

    @property
    def app_host(self) -> str:
        return config.get().APP_HOST

    @property
    def is_admin(self) -> bool:
        return user.is_admin(self.uid)

    async def prevent_confusing_ui_display(
        self, project_key: str | safe.ProjectKey, *, flash_admin_warning: bool = True
    ) -> None:
        if not any((str(p.key) == str(project_key)) for p in (await self.user_projects)):
            if self.is_admin:
                # Admins can view all projects
                # But we must warn them when the project is not one of their own
                # TODO: This code is difficult to test locally
                # TODO: This flash sometimes displays after deleting a project, which is a bug
                if flash_admin_warning:
                    await quart.flash("This is not your project, but you have access as an admin", "warning")
                return
            raise errors.ASFQuartException("You do not have access to this project", errorcode=403)

    async def prevent_confusing_ui_display_committee(self, committee_key: safe.CommitteeKey, die: bool = True) -> bool:
        if str(committee_key) not in self.member_committees:
            if self.is_admin:
                # Admins can view all committees
                # But we must warn them when the committee is not one of their own
                # TODO: As above, this code is difficult to test locally
                await quart.flash("This is not your committee, but you have access as an admin", "warning")
                return True
            if die:
                raise errors.ASFQuartException("You do not have access to this committee", errorcode=403)
            return False
        return True

    async def form_data(self) -> dict[str, Any]:
        if self.__form_data is None:
            self.__form_data = await form.quart_request()
        # Avoid mutations from writing back to our copy
        return self.__form_data.copy()

    def form_data_discard(self, field_names: Sequence[str]) -> None:
        if self.__form_data is None:
            return
        for field_name in field_names:
            self.__form_data.pop(field_name, None)

    async def form_error(self, field_name: str, error_msg: str) -> WerkzeugResponse:
        if self.__form_cls is None:
            raise ValueError("Form class not set")
        if self.__form_data is None:
            raise ValueError("Form data not set")
        model_fields = getattr(self.__form_cls, "model_fields", None)
        if (model_fields is not None) and (field_name not in model_fields):
            raise ValueError(f"Unknown form field: {field_name}")
        errors = [
            pydantic_core.ErrorDetails(
                loc=(field_name,),
                msg=error_msg,
                input=self.__form_data.get(field_name),
                type="atr_error",
            )
        ]
        flash_data = form.flash_error_data(self.__form_cls, errors, self.__form_data)
        summary = form.flash_error_summary(errors, flash_data)

        await quart.flash(summary, category="error")
        await sessions.form_error_put(quart.request.path, flash_data)
        return quart.redirect(quart.request.path)

    async def form_validate(self, form_cls: type[form.Form], context: dict[str, Any]) -> pydantic.BaseModel:
        self.__form_cls = form_cls
        if self.__form_data is None:
            self.__form_data = await form.quart_request()
        return form.validate(form_cls, self.__form_data.copy(), context=context)

    @property
    def host(self) -> str:
        request_host = quart.request.host
        if ":" in request_host:
            domain, port = request_host.split(":")
            # Could be an IPv6 address, so need to check whether port is a valid integer
            if port.isdigit():
                return domain
        return request_host

    def only_user_releases(self, releases: Sequence[sql.Release]) -> list[sql.Release]:
        return util.user_releases(self.uid, releases)

    async def redirect(
        self, route: CommitterRouteFunction[R], success: str | None = None, error: str | None = None, **kwargs: Any
    ) -> WerkzeugResponse:
        """Redirect to a route with a success or error message."""
        return await redirect(route, success, error, **kwargs)

    async def release(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        phase: sql.ReleasePhase | db.NotSet | None = db.NOT_SET,
        latest_revision_number: safe.RevisionNumber | db.NotSet | None = db.NOT_SET,
        data: db.Session | None = None,
        with_committee: bool = True,
        with_project: bool = True,
        with_release_policy: bool = False,
        with_project_release_policy: bool = False,
        with_revisions: bool = False,
        with_distributions: bool = False,
    ) -> sql.Release:
        # We reuse db.NOT_SET as an entirely different sentinel
        # TODO: We probably shouldn't do that, or should make it clearer
        if phase is None:
            phase_value = db.NOT_SET
        elif phase is db.NOT_SET:
            phase_value = sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT
        else:
            phase_value = phase
        revision = db.NOT_SET if (latest_revision_number == db.NOT_SET) else str(latest_revision_number)
        if data is None:
            async with db.session() as data:
                release = await data.release(
                    project_key=str(project_key),
                    version=str(version_key),
                    phase=phase_value,
                    latest_revision_number=revision,
                    _committee=with_committee,
                    _project=with_project,
                    _release_policy=with_release_policy,
                    _project_release_policy=with_project_release_policy,
                    _revisions=with_revisions,
                    _distributions=with_distributions,
                ).demand(errors.ASFQuartException(errors.RELEASE_NOT_FOUND, errorcode=404))
        else:
            release = await data.release(
                project_key=str(project_key),
                version=str(version_key),
                phase=phase_value,
                latest_revision_number=revision,
                _committee=with_committee,
                _project=with_project,
                _release_policy=with_release_policy,
                _project_release_policy=with_project_release_policy,
                _revisions=with_revisions,
                _distributions=with_distributions,
            ).demand(errors.ASFQuartException(errors.RELEASE_NOT_FOUND, errorcode=404))
        return release

    @property
    async def user_candidate_drafts(self) -> list[sql.Release]:
        return await user.candidate_drafts(self.uid, user_projects=self.__projects)

    # @property
    # async def user_committees(self) -> list[models.Committee]:
    #     return ...

    @property
    async def user_projects(self) -> list[sql.Project]:
        if self.__projects is None:
            self.__projects = await user.projects(self.uid)
        return self.__projects[:]


class ElementResponse(quart.Response):
    def __init__(self, element: htm.Element, status: int = 200) -> None:
        super().__init__(str(element), status=status, mimetype="text/html")


class FlashError(RuntimeError):
    """Error that triggers a flash message."""

    user_facing: Final = True


class HeaderValue:
    # TODO: There does not appear to be a general HTTP header construction package in Python
    # The existence of one would help us and others to adhere to the HTTP component of ASVS v5 1.2.1
    # Our validation is slightly more strict than that of Werkzeug

    def __init__(self, value: str, /, **kwargs: str) -> None:
        for text in (value, *kwargs.values()):
            if '"' in text:
                raise ValueError(f"Header value cannot contain double quotes: {text}")
            if "\x00" in text:
                raise ValueError(f"Header value cannot contain null bytes: {text}")
            if ("\r" in text) or ("\n" in text):
                raise ValueError(f"Header value cannot contain CR/LF characters: {text}")

        headers = werkzeug.datastructures.headers.Headers()
        headers.add("X-Header-Value", value, **kwargs)
        werkzeug_value = headers.get("X-Header-Value")
        if werkzeug_value is None:
            raise ValueError("Header value should not be None after validation")

        self.__value = werkzeug_value

    def __str__(self) -> str:
        return self.__value


class PageNav(NamedTuple):
    start: int
    end: int
    previous_offset: int | None
    next_offset: int | None


@dataclasses.dataclass
class PageQuery:
    limit: int = 50
    offset: int = 0


type Public = Committer | None


class RouteFunction(Protocol[R]):
    """Protocol for @app_route decorated functions."""

    __name__: str
    __doc__: str | None

    def __call__(self, *args: Any, **kwargs: Any) -> Awaitable[R]: ...


class ShellResponse(quart.Response):
    # audit_guidance this is an intentional use of x-shellscript without Content-Disposition
    def __init__(self, text: str, status: int = 200) -> None:
        super().__init__(text, status=status, mimetype="text/x-shellscript")


class TextResponse(quart.Response):
    def __init__(self, text: str, status: int = 200) -> None:
        super().__init__(text, status=status, mimetype="text/plain")


class ZipResponse(quart.Response):
    def __init__(
        self,
        response: Any,
        headers: dict[str, HeaderValue],
        status: int = 200,
    ) -> None:
        raw_headers = {name: str(value) for name, value in headers.items()}
        super().__init__(response, status=status, headers=raw_headers, mimetype="application/zip")


async def flash_error(*messages: htm.Element) -> None:
    div = htm.Block(htm.div, classes=".atr-initial")
    for message in messages:
        div.append(message)

    await quart.flash(markupsafe.Markup(str(div.collect())), category="error")


async def flash_success(*messages: htm.Element) -> None:
    div = htm.Block(htm.div, classes=".atr-initial")
    for message in messages:
        div.append(message)

    await quart.flash(markupsafe.Markup(str(div.collect())), category="success")


async def form_error(error: str) -> None:
    pass


def page_nav(offset: int, limit: int, count: int, shown: int) -> PageNav:
    start = 0
    end = 0
    if shown > 0:
        start = offset + 1
        end = offset + shown
    previous_offset = None
    if offset > 0:
        previous_offset = max(offset - limit, 0)
        if (shown == 0) and (0 < count <= offset):
            previous_offset = ((count - 1) // limit) * limit
    next_offset = None
    if (shown > 0) and ((offset + shown) < count):
        next_offset = offset + limit
    return PageNav(start=start, end=end, previous_offset=previous_offset, next_offset=next_offset)


async def redirect[R](
    route: RouteFunction[R], success: str | None = None, error: str | None = None, **kwargs: Any
) -> WerkzeugResponse:
    """Redirect to a route with a success or error message."""
    if success is not None:
        await quart.flash(success, "success")
    elif error is not None:
        await quart.flash(error, "error")
    return quart.redirect(util.as_url(route, **kwargs))


def valid_url(
    url: str,
    host: str,
    scheme: str = "https",
    allow_params: bool = False,
    allow_query: bool = False,
    allow_fragment: bool = False,
) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != scheme:
        return False
    if parsed.netloc != host:
        return False
    if (not allow_params) and parsed.params:
        return False
    if (not allow_query) and parsed.query:
        return False
    if (not allow_fragment) and parsed.fragment:
        return False
    return True


def wants_json_response() -> bool:
    return quart.request.accept_mimetypes.best_match(["application/json", "text/html"]) == "application/json"
