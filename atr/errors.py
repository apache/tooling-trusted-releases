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

import traceback
from collections.abc import Iterator
from typing import Any, Final

import asfquart.base as base
import quart
import werkzeug.exceptions as exceptions

import atr.log as log

_HELP_PAGE: Final = "/docs/troubleshooting"

# Strings for re-use throughout the app
FILE_NOT_FOUND: Final = "File does not exist"
MANIFEST_NOT_FOUND: Final = "No file manifest is available for this ATR revision"
RELEASE_ACTIONS_DISABLED: Final = "Release actions are disabled."
RELEASE_NO_COMMITTEE: Final = "Release has no committee"
RELEASE_NOT_FOUND: Final = "Release does not exist"
REQUEST_FAILED: Final = "An unexpected error occurred"
REVISION_NOT_VOTED_ON: Final = "ATR has no record of a vote on this revision, so it has no download links"

# The rest of ATR takes this type from here, not from asfquart
ASFQuartException = base.ASFQuartException


def action_error_response(
    error: BaseException,
    *,
    summary: str | None = None,
    status: int | None = None,
) -> tuple[quart.Response, int]:
    if status is None:
        status = response_status_code(error)
    text = summary if (summary is not None) else message(error)
    payload: dict[str, Any] = {"ok": False, "message": text}
    if (error_help_id := help_id(error)) is not None:
        payload["help_url"] = help_url(error_help_id)
    payload.update(log.request_context_fields())
    payload.update(traceback_fields(error, status))
    return quart.jsonify(payload), status


def help_id(error: BaseException) -> str | None:
    value = getattr(error, "help_id", None)
    return value if isinstance(value, str) else None


def help_url(section_id: str) -> str:
    return f"{_HELP_PAGE}#{section_id}"


def message(error: BaseException) -> str:
    text = str(error)
    if text == "":
        return type(error).__name__
    return text


def response_status_code(error: BaseException, default: int = 500) -> int:
    if isinstance(error, exceptions.HTTPException):
        return error.code or default
    if isinstance(error, ASFQuartException):
        errorcode = getattr(error, "errorcode", None)
        if isinstance(errorcode, int):
            return errorcode or default
    status = getattr(error, "status", None)
    if isinstance(status, int):
        return status or default
    return default


# audit_guidance ATR source code is public so stack locations are not secret application information
def should_show_traceback(status_code: int) -> bool:
    return status_code == 500


def traceback_fields(error: BaseException, status_code: int) -> dict[str, Any]:
    if not should_show_traceback(status_code):
        return {}
    return {
        "exception_type": type(error).__name__,
        "traceback": traceback_text(error),
    }


def traceback_text(error: BaseException) -> str:
    # audit_guidance Frame locals are excluded so request data and token values are not copied into tracebacks
    # audit_guidance Exception messages are excluded, as they can hold paths and query text
    tb = traceback.TracebackException.from_exception(error, capture_locals=False)
    return "".join(_traceback_lines(tb))


def user_message(error: BaseException, failed: str, *, with_request_id: bool = True) -> str:
    """The text to show a user for an error caught while handling their request."""
    if _written_for_users(error):
        return message(error)
    request_id = log.get_request_id() if with_request_id else None
    if request_id is None:
        return f"{failed}."
    return f"{failed}. Request ID: {request_id}"


def _traceback_lines(tb: traceback.TracebackException) -> Iterator[str]:
    chained = tb.__cause__ or (None if tb.__suppress_context__ else tb.__context__)
    if chained is not None:
        yield from _traceback_lines(chained)
        yield "\n"
    yield "Traceback (most recent call last):\n"
    yield from tb.stack.format()
    yield f"{tb.exc_type_str}\n"


def _written_for_users(error: BaseException) -> bool:
    # Set by error types whose messages ATR writes
    if getattr(error, "user_facing", False):
        return True
    return isinstance(error, ASFQuartException) and (response_status_code(error) < 500)
