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
import re
import urllib.parse
from typing import Annotated, Final, Literal

import pydantic

import atr.form as form
import atr.models.safe as safe

PAT_EXPIRY_DAYS: Final[int] = 180
PAT_NOISY_SECRET_DOMAIN: Final[bytes] = b"releases.apache.org"

# The command line client listens on a loopback port for the browser to bring it the one-time code
# The redirect goes to the IP literal and not to "localhost", as RFC 8252 section 8.3 recommends
CLIENT_LOGIN_CALLBACK_HOST: Final[str] = "127.0.0.1"
CLIENT_LOGIN_CALLBACK_PATH: Final[str] = "/callback"
CLIENT_LOGIN_PAT_LABEL: Final[str] = "atr client login"
# A PKCE S256 challenge is the base64url of a SHA-256 digest without padding, which is always 43 characters
_CLIENT_LOGIN_CHALLENGE: Final = re.compile(r"[A-Za-z0-9_-]{43}")
_CLIENT_LOGIN_STATE: Final = re.compile(r"[A-Za-z0-9_-]{16,128}")

type ADD_TOKEN = Literal["add_token"]
type DELETE_TOKEN = Literal["delete_token"]


class AddTokenForm(form.Form):
    variant: ADD_TOKEN = form.value(ADD_TOKEN)
    label: str = form.label("Label", required=True)

    @pydantic.field_validator("label", mode="after")
    @classmethod
    def validate_label(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Label is required")
        if len(value) > 100:
            raise ValueError("Label must be 100 characters or less")
        return value


class ClientLoginForm(form.Form):
    port: form.Int = form.label("Port", widget=form.Widget.HIDDEN)
    state: str = form.label("State", widget=form.Widget.HIDDEN)
    challenge: str = form.label("Challenge", widget=form.Widget.HIDDEN)
    # The account that the approval page was shown to, and named. The approval is refused if the
    # browser is signed in as another by the time that the form is sent
    uid: str = form.label("ASF UID", widget=form.Widget.HIDDEN)

    @pydantic.field_validator("port", mode="after")
    @classmethod
    def validate_port(cls, value: int) -> int:
        return client_login_port(value)

    @pydantic.field_validator("state", mode="after")
    @classmethod
    def validate_state(cls, value: str) -> str:
        return client_login_state(value)

    @pydantic.field_validator("challenge", mode="after")
    @classmethod
    def validate_challenge(cls, value: str) -> str:
        return client_login_challenge(value)

    @pydantic.field_validator("uid", mode="after")
    @classmethod
    def validate_uid(cls, value: str) -> str:
        if not value:
            raise ValueError("ASF UID is required")
        return client_login_uid(value)


class DeleteTokenForm(form.Form):
    variant: DELETE_TOKEN = form.value(DELETE_TOKEN)
    token_id: form.Int = form.label("Token ID", widget=form.Widget.HIDDEN)


class IssueForm(form.Form):
    pat: str = form.label("PAT", widget=form.Widget.TEXT, required=True)


type TokenForm = Annotated[
    AddTokenForm | DeleteTokenForm,
    form.DISCRIMINATOR,
]


def client_login_callback_url(port: int, code: str, state: str) -> str:
    """The address on the user's own computer that the browser takes the one-time code to."""
    # Only the port comes from the request, so this cannot send the browser, or the code, to another host
    query = urllib.parse.urlencode({"code": code, "state": client_login_state(state)})
    return f"http://{CLIENT_LOGIN_CALLBACK_HOST}:{client_login_port(port)}{CLIENT_LOGIN_CALLBACK_PATH}?{query}"


def client_login_challenge(value: str) -> str:
    if not _CLIENT_LOGIN_CHALLENGE.fullmatch(value):
        raise ValueError("Challenge must be a PKCE S256 challenge")
    return value


def client_login_pat_label(created: datetime.datetime) -> str:
    # ATR revokes the PAT of an earlier client sign in by what its label begins with
    return f"{CLIENT_LOGIN_PAT_LABEL} {created:%Y-%m-%d %H:%M} UTC"


def client_login_port(value: int) -> int:
    # Not a port that needs privileges to listen on
    if not (1024 <= value <= 65535):
        raise ValueError("Port must be between 1024 and 65535")
    return value


def client_login_uid(value: str) -> str:
    """The account that the client expects to be signed in as, or an empty string if it did not say."""
    return str(safe.AsfUid(value)) if value else ""


def client_login_uid_refusal(requested: str, signed_in: str) -> str | None:
    """Why a sign in that the client asked for as one account cannot be approved as another, if it cannot."""
    if (not requested) or (requested == signed_in):
        return None
    return (
        f"The atr client asked to sign in as {requested}, but this browser is signed in to ATR as {signed_in}."
        f" Sign in to ATR as {requested} and run atr login again, or run atr login {signed_in}."
    )


def client_login_state(value: str) -> str:
    if not _CLIENT_LOGIN_STATE.fullmatch(value):
        raise ValueError("State must be 16 to 128 letters, digits, hyphens or underscores")
    return value
