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
import datetime as datetime
import os
import pathlib
import secrets as secrets
import urllib.parse as parse
from typing import Any, Final

import aiohttp
import asfquart
import asfquart.base as base
import jwt
import quart

import atr.config as config
import atr.constants as constants
import atr.db as db
import atr.errors as errors
import atr.ldap as ldap
import atr.log as log
import atr.models.github as github
import atr.models.safe as safe
import atr.user as user
import atr.util as util

# Project JWTs come from the Trusted Publishing exchange. This runs from the exchange, not the GitHub token's exp
PROJECT_JWT_TTL: Final[int] = 5 * 60

_ALGORITHM: Final[str] = "HS256"
_ATR_JWT_AUDIENCE: Final[str] = f"https://{config.get().APP_HOST}/"
_ATR_JWT_ISSUER: Final[str] = f"https://{config.get().APP_HOST}/"
_ATR_JWT_LEEWAY_SECONDS: Final[int] = 2 * 60
_ATR_JWT_PROJECT_CLAIM: Final[str] = "atr_prj"
_ATR_JWT_TTL: Final[int] = 30 * 60
_GITHUB_OIDC_AUDIENCE: Final[str] = f"https://{config.get().APP_HOST}/"
_GITHUB_OIDC_EXPECTED: Final[dict[str, str]] = {
    "enterprise": "the-asf",
    "enterprise_id": "212555",
    "repository_owner": "apache",
    "runner_environment": "github-hosted",
}
_GITHUB_OIDC_ISSUER: Final[str] = "https://token.actions.githubusercontent.com"
_GITHUB_TRUSTED_DOMAINS: Final[list[str]] = ["token.actions.githubusercontent.com"]
_JWT_KEY_APP_EXTENSION: Final[str] = "jwt_secret_key"
_JWT_KEY_HEX_LENGTH: Final[int] = (256 // 8) * 2


class GitHubEventError(errors.ASFQuartException):
    """A GitHub OIDC token from a workflow event that ATR doesn't accept."""

    def __init__(self, event_name: object) -> None:
        accepted = ", ".join(sorted(constants.GITHUB_TRUSTED_EVENTS))
        super().__init__(
            f"GitHub OIDC event {event_name} is not accepted, the workflow must be triggered by one of: {accepted}",
            errorcode=401,
        )
        self.event_name = event_name


@dataclasses.dataclass(frozen=True)
class IssuedToken:
    jwt: str
    expires: int


@dataclasses.dataclass(frozen=True)
class ProjectToken:
    jwt: str
    jti: str
    expires: int


def activate_signing_key(key: str) -> None:
    app = asfquart.app_or_none()
    if app is None:
        raise RuntimeError("Application is not initialised")
    app.extensions[_JWT_KEY_APP_EXTENSION] = key


async def authenticate(*, allow_project: bool = False) -> dict[str, Any]:
    # Verify the request's Bearer JWT, stash the claims on quart.g, and return
    # them. Raises ASFQuartException(401) on any token problem.
    token = _extract_bearer_token(quart.request)
    try:
        claims = await verify(token, allow_project=allow_project)
    except jwt.ExpiredSignatureError as exc:
        log.auth_failure("jwt_token", "jwt_token_expired")
        raise errors.ASFQuartException("Token has expired", errorcode=401) from exc
    except jwt.InvalidSignatureError as exc:
        log.auth_failure("jwt_token", "jwt_signature_invalid")
        raise errors.ASFQuartException("Token signature verification failed", errorcode=401) from exc
    except jwt.InvalidTokenError as exc:
        log.auth_failure("jwt_token", "jwt_token_invalid")
        raise errors.ASFQuartException("Invalid Bearer JWT format", errorcode=401) from exc
    except jwt.PyJWTError as exc:
        log.auth_failure("jwt_token", "jwt_token_invalid_2")
        raise errors.ASFQuartException("Invalid Bearer JWT", errorcode=401) from exc

    if config.get().ADMIN_ONLY and (not claims.get("atr_sys")) and (not user.is_admin(claims.get("sub"))):
        log.auth_failure("jwt_token", "jwt_admin_only")
        raise errors.ASFQuartException("ATR is currently available to administrators only", errorcode=403)

    quart.g.jwt_claims = claims
    log.auth_success("jwt_token")
    return claims


def bearer_subject(request: quart.Request) -> str | None:
    # The signature is checked so that a forged sub can't pick its own bucket, but
    # the LDAP and PAT checks are left to authenticate, which still runs afterwards
    try:
        claims = _decode(_extract_bearer_token(request))
    except errors.ASFQuartException, jwt.PyJWTError:
        return None
    subject = claims.get("sub")
    return subject if isinstance(subject, str) else None


def issue(uid: str, *, ttl: int = _ATR_JWT_TTL, pat_hash: str | None = None, system: bool = False) -> IssuedToken:
    # audit_guidance no explicit typ header or token_type claim is added: the aud claim (_ATR_JWT_AUDIENCE)
    # already acts as an explicit token type discriminator, and every ATR JWT is verified by a single
    # internal verifier — the RFC 9068 typ header is relevant to multi-issuer OAuth2 RS deployments,
    # which this is not. A project JWT (issue_for_project) is told apart by its atr_prj claim, which
    # that one verifier refuses unless the caller asks for project JWTs
    payload = _claims(uid, ttl)
    if pat_hash:
        payload["atr_th"] = pat_hash
    if system:
        payload["atr_sys"] = True
    log.auth_event("jwt_issuance", uid, pat_hash=pat_hash if pat_hash else None)
    return IssuedToken(
        jwt=jwt.encode(payload, _signing_key(), algorithm=_ALGORITHM),
        expires=int(payload["exp"].timestamp()),
    )


def issue_for_project(uid: str, project_key: safe.ProjectKey) -> ProjectToken:
    # The caller has to store a WorkflowJwt row under the jti, or verify will refuse the token
    payload = _claims(uid, PROJECT_JWT_TTL)
    payload[_ATR_JWT_PROJECT_CLAIM] = str(project_key)
    log.auth_event("jwt_issuance", uid, project_key=str(project_key))
    return ProjectToken(
        jwt=jwt.encode(payload, _signing_key(), algorithm=_ALGORITHM),
        jti=payload["jti"],
        expires=int(payload["exp"].timestamp()),
    )


def project_scope(claims: dict[str, Any]) -> str | None:
    """The one project that these claims are limited to, or None when they aren't limited."""
    if _ATR_JWT_PROJECT_CLAIM not in claims:
        return None
    project_key = claims[_ATR_JWT_PROJECT_CLAIM]
    # A malformed claim shouldn't read as no claim
    if (not isinstance(project_key, str)) or (not project_key):
        raise jwt.InvalidTokenError("Invalid Bearer JWT project")
    return project_key


def setup_signing_key(app: base.QuartApp) -> None:
    key = _read_signing_key()
    if key is None:
        key = write_new_signing_key()
    app.extensions[_JWT_KEY_APP_EXTENSION] = key


async def verify(token: str, *, allow_project: bool = False) -> dict[str, Any]:
    # We get the uid for logging here, which does allow faked UIDs to be used, but they'll only be used
    # to be set in an auth_failure log which would show the claimed UID, which we explicitly want for audit context
    # (even if it's not real, we want to know someone tried to auth as that user)
    claims_unsafe = jwt.decode(token, options={"verify_signature": False}, algorithms=[_ALGORITHM])
    asf_uid = claims_unsafe.get("sub")
    log.set_asf_uid(asf_uid)
    claims = _decode(token)
    log.debug(f"JWT claims: {claims}")
    _project_claims_check(claims)
    # Refused by default, so only callers that ask for project JWTs get one
    if (not allow_project) and (project_scope(claims) is not None):
        log.auth_failure("jwt_token", "jwt_project_refused")
        raise errors.ASFQuartException("This token cannot be used with this endpoint", errorcode=403)
    if not isinstance(asf_uid, str):
        log.auth_failure("jwt_token", "jwt_subject_invalid")
        raise jwt.InvalidTokenError("Invalid Bearer JWT subject")
    # System tokens have no LDAP account to check; the PAT recheck below still
    # gates them, so revocation stays immediate.
    is_system = bool(claims.get("atr_sys"))
    if (not is_system) and (not await ldap.is_active(asf_uid)):
        log.auth_failure("jwt_token", "account_deleted_or_banned")
        raise errors.ASFQuartException("Account is disabled", errorcode=401)

    # audit_guidance Revalidating PAT on each request ensures PAT deletion immediately revokes all JWTs issued therefrom
    await _revalidate_pat(claims, is_system)
    await _revalidate_project(claims)
    return claims


async def verify_github_oidc(token: str) -> github.TrustedPublisherPayload:
    """
    Validate a github OIDC token. Note that the "jti" claim is parsed but is not consumed/rejected here
    by design, as multiple calls are expected from a single workflow without re-generating a new token.

    Where we *do* enforce single-use jti is in the SSH register and the JWT exchange - a single token can
    only be used to issue a single SSH key or a single project JWT.
    """
    header = jwt.get_unverified_header(token)
    dangerous_headers = {"jku", "x5u", "jwk"}
    if dangerous_headers.intersection(header.keys()):
        raise errors.ASFQuartException("JWT contains disallowed headers", errorcode=401)
    try:
        async with util.create_secure_session(timeout=aiohttp.ClientTimeout(total=30, connect=10)) as session:
            r = await session.get(
                f"{_GITHUB_OIDC_ISSUER}/.well-known/openid-configuration",
                timeout=aiohttp.ClientTimeout(total=10),
            )
            r.raise_for_status()
            jwks_uri = (await r.json())["jwks_uri"]
    except aiohttp.ClientSSLError as exc:
        log.error(f"TLS failure fetching OIDC config: {exc}")
        raise errors.ASFQuartException(
            f"TLS verification failed for GitHub OIDC endpoint: {exc}",
            errorcode=502,
        ) from exc
    except aiohttp.ClientConnectionError as exc:
        log.error(f"Failed to connect to GitHub OIDC endpoint: {exc}")
        raise errors.ASFQuartException(
            f"Failed to connect to GitHub OIDC endpoint: {exc}",
            errorcode=502,
        ) from exc
    except aiohttp.ClientResponseError as exc:
        log.error(f"GitHub OIDC endpoint returned HTTP {exc.status}: {exc.message}")
        raise errors.ASFQuartException(
            f"GitHub OIDC endpoint returned HTTP {exc.status}: {exc.message}",
            errorcode=502,
        ) from exc
    except (aiohttp.ServerTimeoutError, aiohttp.ClientError) as exc:
        log.warning(f"Failed to fetch OIDC config: {exc}")
        jwks_uri = f"{_GITHUB_OIDC_ISSUER}/.well-known/jwks"

    url = parse.urlparse(jwks_uri)

    if url.hostname not in _GITHUB_TRUSTED_DOMAINS:
        log.error(f"Untrusted domain in GitHub OIDC endpoint: {jwks_uri}")
        raise errors.ASFQuartException("Untrusted domain in GitHub OIDC endpoint", 502)

    if url.scheme != "https":
        log.error(f"Github OIDC returned insecure URI: {jwks_uri}")
        raise errors.ASFQuartException("Github OIDC returned insecure URI", 502)

    jwks_client = jwt.PyJWKClient(jwks_uri)
    signing_key = jwks_client.get_signing_key_from_jwt(token)
    payload = jwt.decode(
        token,
        key=signing_key.key,
        algorithms=["RS256"],
        audience=_GITHUB_OIDC_AUDIENCE,
        issuer=_GITHUB_OIDC_ISSUER,
        options={"require": ["exp", "iat"]},
    )
    _github_oidc_claims_check(payload)
    return github.TrustedPublisherPayload.model_validate(payload)


def write_new_signing_key() -> str:
    key = _new_signing_key()
    _write_signing_key(key)
    return key


def _claims(uid: str, ttl: int) -> dict[str, Any]:
    now = datetime.datetime.now(tz=datetime.UTC)
    return {
        "sub": uid,
        "iss": _ATR_JWT_ISSUER,
        "aud": _ATR_JWT_AUDIENCE,
        "iat": now,
        "nbf": now,
        "exp": now + datetime.timedelta(seconds=ttl),
        "jti": secrets.token_hex(128 // 8),
    }


def _decode(token: str) -> dict[str, Any]:
    return jwt.decode(
        token,
        _signing_key(),
        algorithms=[_ALGORITHM],
        issuer=_ATR_JWT_ISSUER,
        audience=_ATR_JWT_AUDIENCE,
        leeway=_ATR_JWT_LEEWAY_SECONDS,
        options={"require": ["sub", "iss", "aud", "iat", "nbf", "exp", "jti"]},
    )


def _extract_bearer_token(request: quart.Request) -> str:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if (scheme.lower() != "bearer") or (not token):
        raise errors.ASFQuartException(
            "Authentication required. Please provide a valid Bearer token in the Authorization header", errorcode=401
        )
    return token


def _github_oidc_claims_check(payload: dict[str, Any]) -> None:
    for key, value in _GITHUB_OIDC_EXPECTED.items():
        if payload.get(key) != value:
            raise errors.ASFQuartException(
                f"GitHub OIDC payload mismatch: {key} = {payload.get(key)} != {value}",
                errorcode=401,
            )
    event_name = payload.get("event_name")
    if event_name not in constants.GITHUB_TRUSTED_EVENTS:
        raise GitHubEventError(event_name)


def _jwt_key_path() -> pathlib.Path:
    return pathlib.Path(config.get().STATE_DIR) / "secrets" / "generated" / "jwt_secret_key.txt"


def _jwt_key_tmp_path() -> pathlib.Path:
    return pathlib.Path(config.get().STATE_DIR) / "secrets" / "generated" / "jwt_secret_key.txt.tmp"


def _new_signing_key() -> str:
    return secrets.token_hex(256 // 8)


def _project_claims_check(claims: dict[str, Any]) -> None:
    if project_scope(claims) is None:
        return
    # A project JWT can't also be a system or PAT token
    if claims.get("atr_sys") or claims.get("atr_th"):
        log.auth_failure("jwt_token", "jwt_project_claims_invalid")
        raise jwt.InvalidTokenError("Invalid Bearer JWT project")
    # No leeway on expiry for project JWTs
    if claims["exp"] <= datetime.datetime.now(tz=datetime.UTC).timestamp():
        raise jwt.ExpiredSignatureError("Signature has expired")


def _read_signing_key() -> str | None:
    key_path = _jwt_key_path()
    if not key_path.exists():
        return None
    key = key_path.read_text(encoding="utf-8").strip()
    if key == "":
        raise RuntimeError(f"JWT signing key file is empty: {key_path}")
    if len(key) != _JWT_KEY_HEX_LENGTH:
        raise RuntimeError("JWT signing key is not 256 bits")
    return key


async def _revalidate_pat(claims: dict[str, Any], is_system: bool) -> None:
    pat_hash = claims.get("atr_th")
    # A system claim with no PAT hash skipped the LDAP check and has nothing left
    # to validate it, so reject it.
    if is_system and (not pat_hash):
        log.auth_failure("jwt_token", "system_without_pat")
        raise errors.ASFQuartException("Personal Access Token invalid", errorcode=401)
    # Not all JWTs come from PATs, so don't fail on missing atr_th
    if not pat_hash:
        return
    async with db.session() as data:
        # Span both kinds so the branch below can reject a mismatch.
        pat = await data.personal_access_token(pat_hash, is_system=db.NOT_SET).get()
    if not pat:
        log.auth_failure("jwt_token", "pat_hash_invalid")
        raise errors.ASFQuartException("Personal Access Token invalid", errorcode=401)
    # A system JWT must come from a system PAT, and vice versa.
    if pat.is_system != is_system:
        log.auth_failure("jwt_token", "pat_system_mismatch")
        raise errors.ASFQuartException("Personal Access Token invalid", errorcode=401)
    # Only divert to the system path when claim and row agree. Otherwise fall
    # through to the asfuid path, which rejects a null asfuid, so a stray
    # system PAT can't slip past silently.
    if is_system and pat.is_system:
        subject_invalid = claims.get("sub") != constants.SYSTEM_SERVICE_UID
        if subject_invalid or ((pat.allowed_ip is not None) and (not pat.allows_ip(quart.request.remote_addr))):
            log.auth_failure("jwt_token", "system_subject_invalid" if subject_invalid else "system_pat_ip_mismatch")
            raise errors.ASFQuartException("Personal Access Token invalid", errorcode=401)
    else:
        if pat.asfuid is None:
            log.auth_failure("jwt_token", "pat_user_missing")
            raise errors.ASFQuartException("Personal Access Token invalid", errorcode=401)
        if pat.asfuid != claims.get("sub"):
            log.auth_failure("jwt_token", "pat_user_mismatch")
            raise errors.ASFQuartException("Personal Access Token invalid", errorcode=401)
    if pat.is_expired:
        log.auth_failure("jwt_token", "pat_expired")
        raise errors.ASFQuartException("Personal Access Token expired", errorcode=401)


async def _revalidate_project(claims: dict[str, Any]) -> None:
    project_key = project_scope(claims)
    if project_key is None:
        return
    async with db.session() as data:
        row = await data.workflow_jwt(jti=claims["jti"]).get()
    # No row is treated the same as a revoked one
    if (row is None) or row.revoked:
        log.auth_failure("jwt_token", "jwt_project_revoked")
        raise errors.ASFQuartException("Token has been revoked", errorcode=401)
    if (row.project_key != project_key) or (row.asf_uid != claims.get("sub")):
        log.auth_failure("jwt_token", "jwt_project_mismatch")
        raise errors.ASFQuartException("Token has been revoked", errorcode=401)
    if row.expires <= datetime.datetime.now(tz=datetime.UTC).timestamp():
        raise jwt.ExpiredSignatureError("Signature has expired")


def _signing_key() -> str:
    app = asfquart.app_or_none()
    if app is not None:
        key = app.extensions.get(_JWT_KEY_APP_EXTENSION)
        if isinstance(key, str) and key:
            return key
    key = _read_signing_key()
    if key is not None:
        return key
    raise RuntimeError("JWT signing key is not initialised")


def _write_signing_key(key: str) -> None:
    if key == "":
        raise ValueError("JWT signing key must not be empty")
    if len(key) != _JWT_KEY_HEX_LENGTH:
        raise ValueError("JWT signing key must be 256 bits")
    key_path = _jwt_key_path()
    key_tmp_path = _jwt_key_tmp_path()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if key_tmp_path.exists():
        key_tmp_path.unlink()
    temp_fd = os.open(key_tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(temp_fd, "w", encoding="utf-8") as file:
        file.write(key)
        file.flush()
        os.fsync(file.fileno())
    os.chmod(key_tmp_path, 0o400)
    os.replace(key_tmp_path, key_path)
