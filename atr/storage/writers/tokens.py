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

# Removing this will cause circular imports
from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import secrets
import time
import uuid
from typing import Final

import sqlalchemy.exc
import sqlmodel

import atr.constants as constants
import atr.construct as construct
import atr.db as db
import atr.jwtoken as jwtoken
import atr.ldap as ldap
import atr.log as log
import atr.mail as mail
import atr.models.args as args
import atr.models.github as github
import atr.models.safe as safe
import atr.models.sql as sql
import atr.sessions as sessions
import atr.storage as storage
import atr.storage.datatypes as datatypes
import atr.util as util

# How long the client has to exchange the code of a sign in that its user approved in the browser
# The browser hands the code over at once, so this only has to cover a slow machine
CLIENT_LOGIN_CODE_TTL: Final[int] = 120
# What the label of a PAT that a client sign in made begins with
CLIENT_LOGIN_PAT_LABEL: Final[str] = "atr client login"

_SYSTEM_TOKEN_EXPIRY_WARNING_DAYS: Final[frozenset[int]] = frozenset({30, 7, 1})
_USER_TOKEN_EXPIRY_REMINDER_DAYS: Final[frozenset[int]] = frozenset({14, 3})


class GeneralPublic:
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsGeneralPublic,
        data: db.Session,
    ):
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        self.__asf_uid = write.authorisation.asf_uid

    async def client_login_redeem(self, code: str, verifier: str) -> str:
        """Use up the one-time code of a client sign in, and return the ASF UID of the user who approved it."""
        # The caller is not authenticated: the code and the verifier are its only credentials
        # Every failure gets the same answer, so that a caller learns nothing about a code from it
        failed = storage.AccessError("The sign in code is invalid or has expired", status=401)
        code_hash = hash_client_login_code(code)
        via = sql.validate_instrumented_attribute
        login = await self.__data.client_login(code_hash=code_hash).get()
        if login is None:
            log.auth_failure("client_login", "code_unknown")
            raise failed
        asf_uid, challenge, expires = login.asf_uid, login.challenge, login.expires
        # The row goes before anything else is checked, so a code gets one attempt whether it succeeds or not
        # Of two requests with the same code only one deletes the row, and the other stops here
        result = await self.__data.execute(
            sqlmodel.delete(sql.ClientLogin).where(via(sql.ClientLogin.code_hash) == code_hash)
        )
        await self.__data.commit()
        if (getattr(result, "rowcount", 0) or 0) != 1:
            log.auth_failure("client_login", "code_already_used", asf_uid)
            raise failed
        if expires < int(time.time()):
            log.auth_failure("client_login", "code_expired", asf_uid)
            raise failed
        # Only the client that started the sign in has the verifier, so a code that somebody else
        # got hold of, in the browser's history for example, is of no use to them
        if not hmac.compare_digest(client_login_challenge(verifier), challenge):
            log.auth_failure("client_login", "verifier_mismatch", asf_uid)
            raise failed
        return asf_uid


class FoundationCommitter(GeneralPublic):
    def __init__(self, write: storage.Write, write_as: storage.WriteAsFoundationCommitter, data: db.Session):
        super().__init__(write, write_as, data)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid

    async def add_token(
        self, token_hash: str, created: datetime.datetime, expires: datetime.datetime, label: str | None
    ) -> datatypes.PersonalAccessTokenSafe:
        if not label:
            raise ValueError("Label is required")
        pat = sql.PersonalAccessToken(
            asfuid=self.__asf_uid,
            created_by=self.__asf_uid,
            token_hash=token_hash,
            created=created,
            expires=expires,
            label=label,
        )
        self.__data.add(pat)
        await self.__data.commit()
        log.auth_event("pat_issuance", self.__asf_uid, pat_hash=pat.token_hash)
        message = mail.Message(
            email_sender=mail.NOREPLY_EMAIL_ADDRESS,
            email_to=f"{self.__asf_uid}@apache.org",
            subject="ATR - New API Token Created",
            body=f"In ATR a new API token called '{label}' was created for your account. "
            "If you did not create this token, please revoke it immediately.",
        )
        await self.__write_as.mail.send(message, mail.MailFooterCategory.AUTO)
        return datatypes.PersonalAccessTokenSafe.from_sql(pat)

    async def client_login_approve(self, challenge: str) -> str:
        """Record that the user approved a sign in by the command line client, and return its one-time code."""
        # The approval makes a credential for this account, so it has to come from the account's owner
        # An administrator who is browsing as the user is not that
        session = await sessions.read()
        if (
            (not self.__write.authorisation.is_asfquart_session)
            or (session is None)
            or (session.uid != self.__asf_uid)
            or session.admin_uid
        ):
            log.auth_failure("client_login", "not_own_session", self.__asf_uid)
            raise storage.AccessError("A client sign in needs your own signed in session", status=403)
        # Only the hash of the code is stored, as with a PAT
        code = secrets.token_urlsafe(32)
        now = int(time.time())
        self.__data.add(
            sql.ClientLogin(
                code_hash=hash_client_login_code(code),
                asf_uid=self.__asf_uid,
                challenge=challenge,
                created=now,
                expires=now + CLIENT_LOGIN_CODE_TTL,
            )
        )
        await self.__data.commit()
        log.auth_event("client_login_approved", self.__asf_uid)
        self.__write_as.append_to_audit_log(asf_uid=self.__asf_uid)
        return code

    async def client_login_issue(
        self,
        pat_text: str,
        created: datetime.datetime,
        expires: datetime.datetime,
        label: str,
        client_ip: str | None,
        replaces: str | None = None,
    ) -> jwtoken.IssuedToken:
        """Store a new PAT for a client sign in whose code has been redeemed, and issue the first JWT from it.

        replaces is the PAT that the client was using before, if it had one. It is revoked if an
        earlier client sign in by the same user made it, so that signing in again does not pile up PATs.
        """
        # Checked before the PAT is stored, so that a refused sign in leaves nothing behind
        if not await ldap.is_active(self.__asf_uid):
            log.auth_failure("client_login", "account_deleted_or_banned", self.__asf_uid)
            raise storage.AccessError("Authentication failed", status=401)
        pat_hash = hash_pat(pat_text)
        try:
            # add_token emails the user, so a sign in that they did not make does not go unnoticed
            await self.add_token(pat_hash, created, expires, label)
            token = await self.issue_jwt(pat_text, client_ip)
        except BaseException:
            # The client never gets a PAT whose exchange failed, so nobody would hold it and it
            # would stay valid until it expired. BaseException, as a cancelled request is one too
            await self.__data.rollback()
            pat = await self.__data.personal_access_token(pat_hash, asfuid=self.__asf_uid).get()
            if pat is not None:
                await self.__data.delete(pat)
                await self.__data.commit()
                log.auth_event("client_login_pat_discarded", self.__asf_uid, pat_hash=pat_hash)
            raise
        log.auth_event("client_login_completed", self.__asf_uid, pat_hash=pat_hash)
        if replaces is not None:
            try:
                await self.__client_login_replace(replaces, pat_hash)
            except Exception:
                # The sign in has succeeded, and the client must get its new PAT. The old one stays valid
                await self.__data.rollback()
                log.exception("Could not revoke the PAT that a client sign in replaces")
        return token

    async def __client_login_replace(self, replaced_text: str, new_hash: str) -> None:
        # Only a PAT that this user got from an earlier client sign in. One that they made on the
        # tokens page may be in use somewhere else too, and is theirs to revoke
        replaced_hash = hash_pat(replaced_text)
        if replaced_hash == new_hash:
            return
        pat = await self.__data.personal_access_token(replaced_hash, asfuid=self.__asf_uid).get()
        if (pat is None) or (not (pat.label or "").startswith(CLIENT_LOGIN_PAT_LABEL)):
            return
        # audit_guidance this does not end the user's web sessions, as revoking a PAT on the tokens page does:
        # the user has just authenticated in one of them to approve the sign in that replaces this PAT
        await self.__data.delete(pat)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(asf_uid=self.__asf_uid, pat_hash=replaced_hash, replaced_by=new_hash)
        log.auth_event("pat_replaced", self.__asf_uid, pat_hash=replaced_hash, replaced_by=new_hash)

    # audit_guidance PAT deletion revokes associated JWTs
    # audit_guidance JWT verification rechecks PAT existence on every API request
    async def delete_token(self, token_id: int) -> None:
        pat = await self.__data.personal_access_token(id=token_id, asfuid=self.__asf_uid).get()
        if pat is not None:
            await self.__data.delete(pat)
            # A user who revokes a PAT may no longer trust their sessions, so a client sign in that
            # one of them approved, and that has not been exchanged yet, must not complete
            await client_logins_discard(self.__data, self.__asf_uid)
            await self.__data.commit()
            self.__write_as.append_to_audit_log(
                asf_uid=self.__asf_uid,
                token_id=token_id,
            )
            log.auth_event("pat_deleted", self.__asf_uid, pat_hash=pat.token_hash)
            label = pat.label or "[unlabeled]"
            message = mail.Message(
                email_sender=mail.NOREPLY_EMAIL_ADDRESS,
                email_to=f"{self.__asf_uid}@apache.org",
                subject="ATR - Deleted API Token",
                body=f"In ATR an API token called '{label}' was deleted from your account. "
                "If you did not delete this token, please check your account immediately.",
            )
            await self.__write_as.mail.send(message, mail.MailFooterCategory.AUTO)

    async def issue_jwt(self, pat_text: str, client_ip: str | None) -> jwtoken.IssuedToken:
        pat_hash = hash_pat(pat_text)
        pat = await self.__data.personal_access_token(pat_hash, asfuid=self.__asf_uid).get()
        if (pat is None) or pat.is_expired or (not pat.allows_ip(client_ip)):
            log.warning(
                "Authentication failed",
                extra={
                    "reason": "invalid_or_expired_pat",
                },
            )
            raise storage.AccessError("Authentication failed", status=401)

        # Verify account still exists in LDAP and is not banned. is_active handles test mode internally,
        # so the explicit test-mode bypass we used to carry here is no longer needed
        if not await ldap.is_active(self.__asf_uid):
            log.auth_failure("jwt_issuance", "account_deleted_or_banned", self.__asf_uid)
            raise storage.AccessError("Authentication failed", status=401)

        token = jwtoken.issue(self.__asf_uid, pat_hash=pat_hash)
        log.auth_event("jwt_issued", self.__asf_uid, pat_hash=pat_hash)
        pat.last_used = datetime.datetime.now(datetime.UTC)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            pat_hash=pat_hash,
        )
        return token


class CommitteeParticipant(FoundationCommitter):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsCommitteeParticipant,
        data: db.Session,
        committee_key: str,
    ):
        super().__init__(write, write_as, data)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key


class ReleaseManager(CommitteeParticipant):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsReleaseManager,
        data: db.Session,
        committee_key: str,
    ):
        super().__init__(write, write_as, data, committee_key)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key

    async def consume_workflow_jti(self, github_payload: github.TrustedPublisherPayload, fallback: int) -> None:
        """Record a GitHub OIDC token as exchanged, refusing a replay."""
        # Fall back to the lifetime of what's being issued if the token carried no exp, so the row outlives any replay
        record = sql.WorkflowJti(
            jti=github_payload.jti, expires=github_payload.exp or fallback, consumed=int(time.time())
        )
        self.__data.add(record)
        try:
            # The primary key does the work; a second insert of the same jti cannot succeed
            await self.__data.commit()
        except sqlalchemy.exc.IntegrityError as e:
            await self.__data.rollback()
            raise storage.AccessError("GitHub workflow token has already been used", status=409) from e

    async def issue_workflow_jwt(
        self,
        github_uid: str,
        github_nid: int,
        project_key: safe.ProjectKey,
        github_payload: github.TrustedPublisherPayload,
        *,
        source_commit: safe.CommitHash | None = None,
        declare_sources: bool = True,
    ) -> jwtoken.ProjectToken:
        # Consumed first, so a replay is refused before anything is issued
        await self.consume_workflow_jti(github_payload, int(time.time()) + jwtoken.PROJECT_JWT_TTL)
        token = jwtoken.issue_for_project(self.__asf_uid, project_key)
        wj_source_commit = str(source_commit) if (source_commit is not None) else None
        self.__data.add(
            sql.WorkflowJwt(
                jti=token.jti,
                project_key=str(project_key),
                asf_uid=self.__asf_uid,
                github_uid=github_uid,
                github_nid=github_nid,
                # Exclude nbf and exp as we've already validated the token - now protected by the row's expires
                github_payload=github_payload.model_dump(exclude={"exp", "nbf"}),
                source_commit=wj_source_commit,
                declare_sources=declare_sources,
                expires=token.expires,
            )
        )
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            jti=token.jti,
            project_key=str(project_key),
            github_uid=github_uid,
            github_nid=github_nid,
            source_commit=wj_source_commit,
            declare_sources=declare_sources,
            expires=token.expires,
        )
        return token


class CommitteeMember(ReleaseManager):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsCommitteeMember,
        data: db.Session,
        committee_key: str,
    ):
        super().__init__(write, write_as, data, committee_key)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid
        self.__committee_key = committee_key


class FoundationAdmin(FoundationCommitter):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsFoundationAdmin,
        data: db.Session,
    ):
        super().__init__(write, write_as, data)
        self.__write = write
        self.__write_as = write_as
        self.__data = data
        asf_uid = write.authorisation.asf_uid
        if asf_uid is None:
            raise storage.AccessError("Not authorized", status=403)
        self.__asf_uid = asf_uid

    async def add_system_token(
        self,
        token_hash: str,
        created: datetime.datetime,
        expires: datetime.datetime,
        label: str,
        allowed_ip: str | None,
    ) -> datatypes.PersonalAccessTokenSafe:
        if not label:
            raise ValueError("Label is required")
        # asfuid stays null so a system PAT has no owning user; created_by
        # records the minting admin so a leaver's tokens can still be revoked.
        pat = sql.PersonalAccessToken(
            asfuid=None,
            created_by=self.__asf_uid,
            token_hash=token_hash,
            created=created,
            expires=expires,
            label=label,
            is_system=True,
            allowed_ip=allowed_ip,
        )
        self.__data.add(pat)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            pat_hash=token_hash,
            is_system=True,
            allowed_ip=allowed_ip,
        )
        log.auth_event("system_pat_issuance", self.__asf_uid, pat_hash=token_hash, name=label)
        return datatypes.PersonalAccessTokenSafe.from_sql(pat)

    async def issue_system_jwt(self, pat_text: str, client_ip: str | None) -> jwtoken.IssuedToken:
        # No asfuid filter; a system PAT has no owning user.
        pat_hash = hash_pat(pat_text)
        pat = await self.__data.personal_access_token(pat_hash, is_system=True).get()
        if (pat is None) or pat.is_expired or (not pat.allows_ip(client_ip)):
            log.warning(
                "Authentication failed",
                extra={
                    "reason": "invalid_or_expired_system_pat",
                },
            )
            raise storage.AccessError("Authentication failed", status=401)

        token = jwtoken.issue(constants.SYSTEM_SERVICE_UID, pat_hash=pat_hash, system=True)
        log.auth_event(
            "jwt_issued",
            constants.SYSTEM_SERVICE_UID,
            pat_hash=pat_hash,
            pat_owner=pat.created_by,
            name=pat.label,
            issued_by=self.__asf_uid,
        )
        pat.last_used = datetime.datetime.now(datetime.UTC)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            pat_hash=pat_hash,
            pat_owner=pat.created_by,
            name=pat.label,
        )
        return token

    async def list_system_tokens(self) -> list[datatypes.PersonalAccessTokenSafe]:
        tokens = await (
            self.__data.personal_access_token(is_system=True)
            .order_by(sql.validate_instrumented_attribute(sql.PersonalAccessToken.created))
            .all()
        )
        return [datatypes.PersonalAccessTokenSafe.from_sql(token) for token in tokens]

    async def notify_expiring_system_tokens(self, today: datetime.date) -> int:
        # Maintenance runs once a day, so matching the exact day count sends each
        # warning once without having to record it
        tokens = await self.__data.personal_access_token(is_system=True).all()
        queued = 0
        for pat in tokens:
            days_left = (pat.expires.astimezone(datetime.UTC).date() - today).days
            if days_left not in _SYSTEM_TOKEN_EXPIRY_WARNING_DAYS:
                continue
            notice = construct.system_token_expiry_notification(pat.label, pat.created_by, pat.expires, days_left)
            task = sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.MESSAGE_SEND,
                task_args=notice.as_task_args(),
                asf_uid=self.__asf_uid,
            )
            self.__data.add(task)
            queued += 1
        if queued:
            await self.__data.commit()
        return queued

    async def notify_expiring_user_tokens(self, now: datetime.datetime) -> int:
        sent = 0
        for pat in await self.__data.personal_access_token().all():
            days = self.__user_token_reminder_days(pat, now)
            if days is None:
                continue
            if await self.__user_token_reminder_send(pat):
                await self.__user_token_reminder_record(pat, days)
                sent += 1
        return sent

    async def notify_revoked_pat_owners(self, revocation_id: str, subject: str, body: str) -> int | None:
        via = sql.validate_instrumented_attribute
        claim = (
            sqlmodel.delete(sql.TextValue)
            .where(via(sql.TextValue.ns) == "pat_revocation", via(sql.TextValue.key) == revocation_id)
            .returning(via(sql.TextValue.value))
        )
        value = (await self.__data.execute(claim)).scalar_one_or_none()
        if value is None:
            return None
        revocation = datatypes.PATRevocation.model_validate_json(value)
        if revocation.actor != self.__asf_uid:
            raise storage.AccessError("This PAT revocation belongs to another administrator", status=403)
        sender = f"{self.__asf_uid}@apache.org"
        bcc = [f"{uid}@apache.org" for uid in revocation.owners if uid != self.__asf_uid]
        notice = args.Send(
            email_sender=sender,
            email_to=sender,
            email_bcc=bcc,
            subject=subject,
            body=body,
            in_reply_to=None,
            footer_category=mail.MailFooterCategory.USER,
            pat_revocation_notice=bool(bcc),
        )
        task = sql.Task(task_type=sql.TaskType.MESSAGE_SEND, task_args=notice.as_task_args(), asf_uid=self.__asf_uid)
        self.__data.add(task)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(revocation_id=revocation_id, task_id=task.id, bcc_count=len(bcc))
        return len(revocation.owners)

    async def notify_trusted_publisher_failure(
        self,
        reason: str,
        detail: str,
        failed: datetime.datetime,
        source_ip: str | None,
        suppressed: int,
    ) -> None:
        notification = construct.trusted_publisher_failure_notification(reason, detail, failed, source_ip, suppressed)
        self.__data.add(
            sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.MESSAGE_SEND,
                task_args=notification.as_task_args(),
                asf_uid=self.__asf_uid,
            )
        )
        await self.__data.commit()

    async def pat_revocation(self, revocation_id: str) -> datatypes.PATRevocation | None:
        value = await self.__data.ns_text_get("pat_revocation", revocation_id)
        if value is None:
            return None
        revocation = datatypes.PATRevocation.model_validate_json(value)
        if revocation.actor != self.__asf_uid:
            raise storage.AccessError("This PAT revocation belongs to another administrator", status=403)
        return revocation

    async def revoke_all_project_jwts(self) -> int:
        """Revoke every project JWT that could still be used. Returns count of revoked tokens."""
        via = sql.validate_instrumented_attribute
        statement = (
            sqlmodel.update(sql.WorkflowJwt)
            .where(via(sql.WorkflowJwt.revoked).is_(False), via(sql.WorkflowJwt.expires) > int(time.time()))
            .values(revoked=True)
        )
        result = await self.__data.execute(statement)
        count = getattr(result, "rowcount", 0) or 0
        await self.__data.commit()
        if count > 0:
            self.__write_as.append_to_audit_log(project_jwts_revoked=count)
            log.auth_event("project_jwt_all_users_revoke", self.__asf_uid, project_jwts_revoked=count)
        return count

    async def revoke_all_user_tokens(self, target_asf_uid: str) -> int:
        """Revoke all PATs that a specified user owns or created, and their project JWTs. Returns count revoked."""
        # OR on created_by so a user's system PATs go too.
        via = sql.validate_instrumented_attribute
        stmt = sqlmodel.select(sql.PersonalAccessToken).where(
            sqlmodel.or_(
                via(sql.PersonalAccessToken.asfuid) == target_asf_uid,
                via(sql.PersonalAccessToken.created_by) == target_asf_uid,
            )
        )
        tokens = await self.__data.query_all(stmt)
        for token in tokens:
            await self.__data.delete(token)
        # A project JWT has no PAT behind it, so it's revoked through its own row
        # Expired rows are left for the maintenance task
        project_jwts = await self.__data.query_all(
            sqlmodel.select(sql.WorkflowJwt).where(
                via(sql.WorkflowJwt.asf_uid) == target_asf_uid,
                via(sql.WorkflowJwt.revoked).is_(False),
                via(sql.WorkflowJwt.expires) > int(time.time()),
            )
        )
        for project_jwt in project_jwts:
            project_jwt.revoked = True
        count = len(tokens) + len(project_jwts)
        # A client sign in that is waiting to be exchanged would give the user a new PAT
        pending = await client_logins_discard(self.__data, target_asf_uid)

        if (count > 0) or (pending > 0):
            await self.__data.commit()
        if count > 0:
            self.__write_as.append_to_audit_log(
                target_asf_uid=target_asf_uid,
                tokens_revoked=len(tokens),
                project_jwts_revoked=len(project_jwts),
            )
            log.auth_event("pat_bulk_revoke", target_asf_uid, by=self.__asf_uid)
            message = mail.Message(
                email_sender=mail.NOREPLY_EMAIL_ADDRESS,
                email_to=f"{target_asf_uid}@apache.org",
                subject="ATR - Security alert: API tokens revoked by administrator",
                body=f"An administrator has revoked all API tokens ({count}) for your ATR account. "
                "If you did not expect this action, please contact ASF Tooling.",
            )
            await self.__write_as.mail.send(message, mail.MailFooterCategory.AUTO)
        return count

    async def revoke_all_users_tokens(self) -> datatypes.PATRevocation | None:
        via = sql.validate_instrumented_attribute
        stmt = (
            sqlmodel.delete(sql.PersonalAccessToken)
            .where(via(sql.PersonalAccessToken.is_system).is_(False))
            .returning(via(sql.PersonalAccessToken.asfuid))
        )
        owners = (await self.__data.execute(stmt)).scalars().all()
        # Client sign ins that are waiting to be exchanged would give their users new PATs
        await client_logins_discard(self.__data, None)
        if not owners:
            await self.__data.commit()
            return None
        revocation = datatypes.PATRevocation(
            id=uuid.uuid4().hex,
            actor=self.__asf_uid,
            revoked=datetime.datetime.now(datetime.UTC),
            count=len(owners),
            owners=sorted({uid for uid in owners if uid is not None}),
        )
        await self.__data.ns_text_set("pat_revocation", revocation.id, revocation.model_dump_json(), commit=False)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(tokens_revoked=revocation.count, revocation_id=revocation.id)
        log.auth_event("pat_all_users_revoke", self.__asf_uid, tokens_revoked=revocation.count)
        return revocation

    async def revoke_system_token(self, token_id: int) -> bool:
        pat = await self.__data.personal_access_token(id=token_id, is_system=True).get()
        if pat is None:
            return False
        await self.__data.delete(pat)
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            pat_hash=pat.token_hash,
            token_id=token_id,
            is_system=True,
        )
        log.auth_event("system_pat_revoke", self.__asf_uid, pat_hash=pat.token_hash, name=pat.label)
        return True

    async def rotate_jwt_signing_key(self) -> None:
        key = await asyncio.to_thread(jwtoken.write_new_signing_key)
        log.auth_event("jwt_key_rotation", self.__asf_uid)
        jwtoken.activate_signing_key(key)
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            action="rotate_jwt_signing_key",
        )

    async def rotate_system_token(
        self, token_id: int, token_hash: str, created: datetime.datetime, expires: datetime.datetime
    ) -> datatypes.PersonalAccessTokenSafe | None:
        pat = await self.__data.personal_access_token(id=token_id, is_system=True).get()
        if pat is None:
            return None
        # Swapping the hash in place keeps the label and IP restrictions, and kills
        # the old secret along with any JWTs issued from it, since those are
        # rechecked against the PAT hash on every request
        previous_hash = pat.token_hash
        pat.token_hash = token_hash
        pat.created = created
        pat.expires = expires
        pat.last_used = None
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            pat_hash=token_hash,
            previous_pat_hash=previous_hash,
            token_id=token_id,
            is_system=True,
        )
        log.auth_event("system_pat_rotate", self.__asf_uid, pat_hash=token_hash, name=pat.label)
        return datatypes.PersonalAccessTokenSafe.from_sql(pat)

    async def set_system_token_allowed_ip(self, token_id: int, allowed_ip: str | None) -> bool:
        pat = await self.__data.personal_access_token(id=token_id, is_system=True).get()
        if pat is None:
            return False
        previous_allowed_ip = pat.allowed_ip
        pat.allowed_ip = allowed_ip
        await self.__data.commit()
        # Both values go to the audit log so a tightening or loosening of the
        # restriction can be traced later
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            pat_hash=pat.token_hash,
            token_id=token_id,
            is_system=True,
            allowed_ip=allowed_ip,
            previous_allowed_ip=previous_allowed_ip,
        )
        log.auth_event("system_pat_ip_update", self.__asf_uid, pat_hash=pat.token_hash, name=pat.label)
        return True

    def __user_token_reminder_days(self, pat: sql.PersonalAccessToken, now: datetime.datetime) -> int | None:
        if pat.expires <= now:
            return None
        days_left = (pat.expires.date() - now.date()).days
        due = [days for days in _USER_TOKEN_EXPIRY_REMINDER_DAYS if days >= days_left]
        if not due:
            return None
        if (pat.expiry_reminder_days is not None) and (pat.expiry_reminder_days <= min(due)):
            return None
        return min(due)

    async def __user_token_reminder_record(self, pat: sql.PersonalAccessToken, days: int) -> None:
        via = sql.validate_instrumented_attribute
        reminder_days = via(sql.PersonalAccessToken.expiry_reminder_days)
        await self.__data.execute(
            sqlmodel.update(sql.PersonalAccessToken)
            .where(
                via(sql.PersonalAccessToken.id) == pat.id,
                via(sql.PersonalAccessToken.token_hash) == pat.token_hash,
                sqlmodel.or_(reminder_days.is_(None), reminder_days > days),
            )
            .values(expiry_reminder_days=days)
        )
        await self.__data.commit()

    async def __user_token_reminder_send(self, pat: sql.PersonalAccessToken) -> bool:
        label = pat.label or "[unlabeled]"
        last_used = f"{util.format_datetime(pat.last_used)} UTC" if (pat.last_used is not None) else "never"
        message = mail.Message(
            email_sender=mail.NOREPLY_EMAIL_ADDRESS,
            email_to=f"{pat.asfuid}@apache.org",
            subject="ATR - API Token Expiring Soon",
            body=f"In ATR your API token called '{label}' expires on {util.format_datetime(pat.expires)} UTC.\n\n"
            f"Last used: {last_used}\n\n"
            "When it expires, anything that uses it, such as the atr command line client or the Maven plugin, "
            f"will stop working. To replace it, create a new token at {util.absolute_url('/tokens')}, use it in "
            "place of the old one, and then revoke the old one.",
        )
        try:
            _mid, errors = await self.__write_as.mail.send(message, mail.MailFooterCategory.AUTO)
        except Exception:
            log.exception(f"Token expiry reminder to {pat.asfuid} failed")
            return False
        return not errors


async def client_logins_discard(data: db.Session, asf_uid: str | None) -> int:
    """Delete the client sign ins of a user, or of every user, that are approved and not yet exchanged.

    Does not commit. Returns how many there were."""
    via = sql.validate_instrumented_attribute
    statement = sqlmodel.delete(sql.ClientLogin)
    if asf_uid is not None:
        statement = statement.where(via(sql.ClientLogin.asf_uid) == asf_uid)
    result = await data.execute(statement)
    return getattr(result, "rowcount", 0) or 0


def client_login_challenge(verifier: str) -> str:
    """The PKCE S256 challenge of a verifier, as in RFC 7636: BASE64URL(SHA256(verifier)) without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def hash_client_login_code(code: str) -> str:
    return hashlib.sha3_256(code.encode()).hexdigest()


def hash_pat(pat_text: str) -> str:
    return hashlib.sha3_256(pat_text.encode()).hexdigest()
