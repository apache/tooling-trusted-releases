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
import hashlib
from typing import Literal

import noisysecrets
import pydantic
import quart
import quart_rate_limiter as rate_limiter

import atr.blueprints.post as post
import atr.config as config
import atr.errors as errors
import atr.get as get
import atr.htm as htm
import atr.sessions as sessions
import atr.shared as shared
import atr.storage as storage
import atr.template as template
import atr.web as web


@rate_limiter.rate_limit(10, datetime.timedelta(hours=1))
@post.typed
async def client_post(
    session: web.Committer, _tokens_client: Literal["tokens/client"], login_form: shared.tokens.ClientLoginForm
) -> web.QuartResponse:
    """
    URL: /tokens/client
    Approve a sign in by the command line client, and send the browser to it with a one-time code.
    """
    # The form names the account that the approval page was shown to, which is the one that the
    # client asked for if it asked for one. The browser may have been signed in as another since
    if login_form.uid != session.uid:
        raise errors.ASFQuartException(
            f"This sign in was offered to {login_form.uid}, but this browser is now signed in to ATR as"
            f" {session.uid}. Run atr login again.",
            errorcode=403,
        )
    async with storage.write(session) as write:
        wafc = write.as_foundation_committer()
        # Refused there for a session that is not the user's own, such as one browsing as them
        code = await wafc.tokens.client_login_approve(login_form.challenge)
    callback_url = shared.tokens.client_login_callback_url(login_form.port, code, login_form.state)

    page = htm.Block()
    page.h1["Returning to the command line client"]
    page.p[
        "Your browser should now go back to the ",
        htm.code["atr"],
        " client on this computer. If nothing happens within a few seconds, ",
        htm.a(href=callback_url)["continue to the client"],
        ".",
    ]
    page.p[
        "The address that your browser goes to is a credential until the client has used it. ",
        "Do not share it, and do not paste it anywhere.",
    ]
    content = await template.blank(
        title="Returning to the command line client",
        description="Completing a sign in by the atr command line client.",
        content=page.collect(),
    )
    response = quart.Response(content, mimetype="text/html")
    # Not a redirect: the Content Security Policy has form-action 'self', and browsers apply that
    # to every redirect that follows a form submission. A Refresh is a new navigation
    response.headers["Refresh"] = f"0; url={callback_url}"
    # The page has the one-time code in it
    response.headers["Cache-Control"] = "no-store"
    return response


@rate_limiter.rate_limit(100, datetime.timedelta(hours=1))
@post.typed
async def jwt_post(session: web.Committer, _tokens_jwt: Literal["tokens/jwt"]) -> web.QuartResponse:
    """
    URL: /tokens/jwt
    """
    if config.is_production_mode():
        return quart.abort(404)

    try:
        form = shared.tokens.IssueForm.model_validate(await session.form_data())
    except pydantic.ValidationError:
        return quart.abort(400)

    async with storage.write(session) as write:
        wafc = write.as_foundation_committer()
        token = await wafc.tokens.issue_jwt(form.pat, quart.request.remote_addr)
    response = web.TextResponse(token.jwt)
    response.headers["Cache-Control"] = "no-store"
    return response


@rate_limiter.rate_limit(10, datetime.timedelta(hours=1))
@post.typed
async def tokens(
    session: web.Committer, _tokens: Literal["tokens"], token_form: shared.tokens.TokenForm
) -> web.WerkzeugResponse:
    """
    URL: /tokens
    """
    match token_form:
        case shared.tokens.AddTokenForm() as add_form:
            return await _add_token(session, add_form)

        case shared.tokens.DeleteTokenForm() as delete_form:
            return await _delete_token(session, delete_form)


async def _add_token(session: web.Committer, add_form: shared.tokens.AddTokenForm) -> web.WerkzeugResponse:
    plaintext = noisysecrets.create(shared.tokens.PAT_NOISY_SECRET_DOMAIN).decode("ascii")
    token_hash = hashlib.sha3_256(plaintext.encode()).hexdigest()
    created = datetime.datetime.now(datetime.UTC)
    expires = created + datetime.timedelta(days=shared.tokens.PAT_EXPIRY_DAYS)

    async with storage.write() as write:
        wafc = write.as_foundation_committer()
        await wafc.tokens.add_token(
            token_hash,
            created,
            expires,
            add_form.label,
        )

    await web.flash_success(
        htm.p[
            htm.strong["Your new token"],
            " is ",
            htm.code(".bg-light.border.rounded.px-1.text-break")[plaintext],
        ],
        htm.p(".mb-0")["Copy it now as you will not be able to see it again."],
    )
    return await session.redirect(get.tokens.tokens)


async def _delete_token(session: web.Committer, delete_form: shared.tokens.DeleteTokenForm) -> web.WerkzeugResponse:
    # audit_guidance token ownership verified in storage layer via authenticated user's asfuid
    async with storage.write(session) as write:
        wafc = write.as_foundation_committer()
        await wafc.tokens.delete_token(delete_form.token_id)
    # audit_guidance revoking a PAT terminates all of this user's OAuth sessions, in case the token was created by
    # an attacker-controlled session
    await sessions.terminate_current_users_sessions(session.uid)
    return await session.redirect(get.tokens.tokens)
