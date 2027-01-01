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

import dataclasses
from typing import Literal

import atr.blueprints.get as get
import atr.config as config
import atr.errors as errors
import atr.form as form
import atr.htm as htm
import atr.post as post
import atr.shared as shared
import atr.storage as storage
import atr.storage.datatypes as datatypes
import atr.template as template
import atr.util as util
import atr.web as web


@dataclasses.dataclass
class ClientLoginQuery:
    port: int = 0
    state: str = ""
    challenge: str = ""
    uid: str = ""


@get.typed
async def client(session: web.Committer, _tokens_client: Literal["tokens/client"], query_args: ClientLoginQuery) -> str:
    """
    URL: /tokens/client
    Ask the user to approve a sign in that the command line client on their computer started.
    """
    # Nothing is changed by showing this page: the sign in goes ahead only when the form below is posted,
    # which the CSRF check makes something that only this page can do
    try:
        port = shared.tokens.client_login_port(query_args.port)
        state = shared.tokens.client_login_state(query_args.state)
        challenge = shared.tokens.client_login_challenge(query_args.challenge)
        requested_uid = shared.tokens.client_login_uid(query_args.uid)
    except ValueError as e:
        raise errors.ASFQuartException(f"This is not a sign in link from the atr client: {e}", errorcode=400)
    # The approval makes a credential for the account, so an administrator who is browsing as its
    # owner cannot give it. The writer refuses this too
    if session.admin_uid:
        raise errors.ASFQuartException("A client sign in cannot be approved while browsing as a user", errorcode=403)
    # The client checks the account that it is given as well, as a link can be changed on its way here
    if refusal := shared.tokens.client_login_uid_refusal(requested_uid, session.uid):
        raise errors.ASFQuartException(refusal, errorcode=403)

    page = htm.Block()
    page.h1["Sign in to the command line client"]
    page.p[
        "A program on this computer is asking to use ATR as ",
        htm.strong[session.uid],
        ". Approve only if you have just run ",
        htm.code["atr login"],
        " yourself.",
    ]
    page.div(".alert.alert-warning.mb-3")[
        htm.p(".fw-semibold.mb-1")["If you approve:"],
        htm.ul(".mb-0")[
            htm.li[
                "ATR creates a personal access token for your account, valid for ",
                f"{shared.tokens.PAT_EXPIRY_DAYS} days, and sends you an email to say so.",
            ],
            htm.li[
                "The token goes to the program that is listening on port ",
                htm.code[str(port)],
                " of this computer, which can then act through the ATR API as you.",
            ],
            htm.li[
                "You can revoke the token at any time on the ",
                htm.a(href=util.as_url(tokens))["Tokens page"],
                ".",
            ],
        ],
    ]
    page.p[
        "Your browser then goes to an address on this computer that begins ",
        htm.code[f"http://{shared.tokens.CLIENT_LOGIN_CALLBACK_HOST}:{port}/"],
        ". Treat that address like a password: do not share it, and do not paste it anywhere.",
    ]
    approve_form = await form.render(
        model_cls=shared.tokens.ClientLoginForm,
        action=util.as_url(post.tokens.client_post),
        form_classes=".mb-0",
        submit_label="Approve sign in",
        cancel_url=util.as_url(tokens),
        # The account that this page names, and not the one that the client asked for, which is
        # the same or not given. The approval is then for the account that the user was shown
        defaults={"port": port, "state": state, "challenge": challenge, "uid": session.uid},
        empty=True,
    )
    page.append(approve_form)

    return await template.blank(
        title="Sign in to the command line client",
        description="Approve a sign in by the atr command line client.",
        content=page.collect(),
    )


@get.typed
async def tokens(_session: web.Committer, _tokens: Literal["tokens"]) -> str:
    """
    URL: /tokens
    """
    async with storage.read_as_foundation_committer() as rafc:
        tokens_list = await rafc.tokens.own_personal_access_tokens()
        most_recent_pat = await rafc.tokens.most_recent_jwt_pat()

    page = htm.Block()
    page.h1["Tokens"]
    page.h2["Personal Access Tokens (PATs)"]
    page.p[
        """Generate tokens for API access. For security, the plaintext
        token is shown only once when you create it. You can revoke tokens
        you no longer need."""
    ]
    page.div(".alert.alert-warning.mb-3")[
        htm.p(".fw-semibold.mb-1")["Note:"],
        htm.p(".mb-0")[
            "Revoking any token will log you out of every ATR session for security. You will need to sign in again."
        ],
    ]
    add_form = await form.render(
        model_cls=shared.tokens.AddTokenForm,
        form_classes=".mb-0",
        submit_label="Generate token",
    )
    page.div(".card.mb-4")[
        htm.div(".card-header")["Generate new token"],
        htm.div(".card-body")[add_form],
    ]
    await _build_tokens_table(page, tokens_list)

    typescripts: list[str] = []
    if not config.is_production_mode():
        page.h2["JSON Web Token (JWT)"]
        jwt_section = htm.Block()
        jwt_section.p[
            """Use a PAT to generate a JSON Web Token (JWT) to authenticate calls to ATR's
            private API routes. Treat the token like a password and include it
            in the Authorization header as a Bearer token when invoking the
            protected endpoints."""
        ]
        issue_form = await form.render(
            model_cls=shared.tokens.IssueForm,
            action=util.as_url(post.tokens.jwt_post),
            form_classes="#issue-jwt-form",
            submit_label="Generate JWT",
        )
        jwt_section.div(".card.mb-4")[
            htm.div(".card-header")["Generate new JWT"],
            htm.div(".card-body")[issue_form],
        ]
        jwt_section.div(id="jwt-container", class_="d-none")[
            htm.p["Copy the below value. It will be cleared in ", htm.span(id="time-remaining")],
            htm.pre(id="jwt-output", class_="mt-2 p-3 atr-word-wrap border rounded w-50"),
        ]
        if most_recent_pat and most_recent_pat.last_used:
            jwt_section.p(".mt-3")[
                "You most recently used a PAT to issue a JWT at ",
                htm.strong[util.format_datetime(most_recent_pat.last_used) + "Z"],
                ", using the PAT labelled ",
                htm.code[most_recent_pat.label or "[Untitled]"],
                ".",
            ]
        page.append(jwt_section)
        typescripts.append("create-a-jwt")

    return await template.blank(
        title="Tokens",
        description="Manage your tokens.",
        content=page.collect(),
        typescripts=typescripts,
    )


async def _build_tokens_table(page: htm.Block, tokens_list: list[datatypes.PersonalAccessTokenSafe]) -> None:
    if not tokens_list:
        page.p["No tokens found."]
        return

    tbody = htm.Block(htm.tbody)
    for t in tokens_list:
        if not t.id:
            continue

        delete_form = await form.render(
            model_cls=shared.tokens.DeleteTokenForm,
            action=util.as_url(post.tokens.tokens),
            form_classes=".mb-0",
            submit_classes="btn-sm btn-danger",
            submit_label="Revoke",
            confirm="Revoking this token will log you out of every session. Continue?",
            defaults={"token_id": t.id},
            empty=True,
        )
        tbody.tr(".align-middle")[
            htm.td[t.label or ""],
            htm.td[util.format_datetime(t.created)],
            htm.td[util.format_datetime(t.expires)],
            htm.td[util.format_datetime(t.last_used) if t.last_used else "Never"],
            htm.td[delete_form],
        ]

    page.table(".table.table-striped")[
        htm.thead[
            htm.tr[
                htm.th["Label"],
                htm.th["Created"],
                htm.th["Expires"],
                htm.th["Last used"],
                htm.th[""],
            ]
        ],
        tbody.collect(),
    ]
