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

import datetime
from typing import Literal

import sqlalchemy
import sqlmodel

import atr.config as config
import atr.constants as constants
import atr.construct as construct
import atr.db as db
import atr.db.interaction as interaction
import atr.errors as errors
import atr.log as log
import atr.mail as mail
import atr.models as models
import atr.models.args as args
import atr.models.results as results
import atr.models.safe as safe
import atr.models.sql as sql
import atr.registry as registry
import atr.storage as storage
import atr.tabulate as tabulate
import atr.user as user
import atr.util as util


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

    async def cast_trusted(  # noqa: C901
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        choice: sql.VoteChoice,
        comment: str,
        fullname: str,
        expected_vote_seq: int | None = None,
        expected_vote_mode: sql.VoteMode | None = None,
    ) -> tuple[list[str], str]:
        await self.__data.begin_immediate()
        try:
            release = await self.__data.release(
                project_key=str(project_key),
                version=str(version_key),
                phase=sql.ReleasePhase.RELEASE_CANDIDATE,
                _project=True,
                _committee=True,
            ).get()
            if release is None:
                await self.__data.rollback()
                return [], "Vote is no longer open."
            self.__write.ensure_release_writable(release)
            if (expected_vote_mode is not None) and (expected_vote_mode != sql.VoteMode.TRUSTED):
                await self.__data.rollback()
                return [], "The vote form is stale, please refresh and try again."
            if release.effective_vote_mode != sql.VoteMode.TRUSTED:
                await self.__data.rollback()
                return [], "This release is not accepting votes on ATR."
            if release.current_vote_seq is None:
                await self.__data.rollback()
                return [], "Vote serial is missing, please refresh and try again."
            if (expected_vote_seq is not None) and (release.current_vote_seq != expected_vote_seq):
                await self.__data.rollback()
                return [], "The vote form is stale, please refresh and try again."
            if release.committee is None:
                await self.__data.rollback()
                return [], "The committee for this release was not found."
            if release.latest_revision_number is None:
                await self.__data.rollback()
                return [], "No revision found for this release."

            vote_round = None
            if release.committee.is_podling:
                vote_round = 2 if (release.podling_thread_id is not None) else 1
            is_binding, _binding_committee = await user.is_binding_for_release(
                release.committee,
                self.__asf_uid,
                vote_round,
                project_key=release.project_key,
                caller_data=self.__data,
            )
            potency_label = _vote_potency_label(release, is_binding)

            start_task = await interaction.release_current_vote_task(release, self.__data)
            if start_task is None:
                await self.__data.rollback()
                return [], "No vote task found."
            vote_result = start_task.result
            if vote_result is None:
                await self.__data.rollback()
                return [], "Vote task has not completed yet."
            if not isinstance(vote_result, results.VoteInitiate):
                await self.__data.rollback()
                return [], "Vote task result is not a VoteInitiate result."
            start_mid = interaction.task_mid_get(start_task)
            if start_mid is None:
                await self.__data.rollback()
                return [], "No vote thread found."
            email_to: str = start_task.task_args["email_to"]
            email_cc: list[str] = start_task.task_args.get("email_cc", [])
            email_bcc: list[str] = start_task.task_args.get("email_bcc", [])
            email_sender = f"{self.__asf_uid}@apache.org"
            subject = f"Re: {vote_result.subject}"
            body_text = format_vote_email_body(
                vote=choice.value,
                asf_uid=self.__asf_uid,
                fullname=fullname,
                is_binding=is_binding,
                comment=comment,
                potency_label=potency_label,
            )

            previous_ballot_query = (
                sqlmodel.select(sql.BallotPaper)
                .where(sql.BallotPaper.release_key == release.key)
                .where(sql.BallotPaper.vote_seq == release.current_vote_seq)
                .where(sql.BallotPaper.voter_asf_uid == self.__asf_uid)
                .where(sql.BallotPaper.vote_mode == sql.VoteMode.TRUSTED)
                .order_by(sql.validate_instrumented_attribute(sql.BallotPaper.id).desc())
                .limit(1)
            )
            previous_ballot = (await self.__data.execute(previous_ballot_query)).scalar_one_or_none()

            receipt_message_id = mail.message_id_create()
            task = sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.MESSAGE_SEND,
                task_args=args.Send(
                    email_sender=email_sender,
                    email_to=email_to,
                    subject=subject,
                    body=body_text,
                    in_reply_to=start_mid,
                    email_cc=email_cc,
                    email_bcc=email_bcc,
                    message_id=receipt_message_id,
                    footer_category=mail.MailFooterCategory.USER,
                ).as_task_args(),
                asf_uid=self.__asf_uid,
                project_key=release.project.key,
                version_key=release.version,
            )
            ballot = sql.BallotPaper(
                release_key=release.key,
                vote_seq=release.current_vote_seq,
                vote_round=vote_round,
                vote_mode=sql.VoteMode.TRUSTED,
                voter_asf_uid=self.__asf_uid,
                voter_fullname=fullname,
                choice=choice,
                comment=comment,
                is_binding_at_cast=is_binding,
                revision_number_at_cast=release.latest_revision_number,
                receipt_message_id=receipt_message_id,
            )
            self.__data.add_all([task, ballot])
            await self.__data.flush()
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise

        self.__write_as.append_to_audit_log(
            ballot_id=ballot.id,
            release_key=release.key,
            vote_seq=release.current_vote_seq,
            vote_round=vote_round,
            voter_asf_uid=self.__asf_uid,
            choice=choice.value,
            is_binding_at_cast=is_binding,
            receipt_message_id=receipt_message_id,
            replaced_ballot_id=previous_ballot.id if (previous_ballot is not None) else None,
        )
        return [email_to], ""

    async def send_user_vote(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        vote: str,
        comment: str,
        fullname: str,
        *,
        expected_vote_seq: int | None,
    ) -> tuple[list[str], str]:
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            _project=True,
            _committee=True,
        ).demand(storage.AccessError("Release not found", status=404))
        storage.ensure_project_active(release.project)
        # Get the email thread
        latest_vote_task = await interaction.release_current_vote_task(release)
        if latest_vote_task is None:
            return [], "No vote task found."
        early_second_round = latest_vote_task.task_args.get("vote_seq") != expected_vote_seq
        if early_second_round:
            latest_vote_task = await self.__early_second_round_task(release, expected_vote_seq)
        if latest_vote_task is None:
            return [], "The vote form is stale, please refresh and try again."
        if release.committee is None:
            return [], "The committee for this release was not found."
        vote_round = None
        if release.committee.is_podling:
            vote_round = 2 if (early_second_round or (release.podling_thread_id is not None)) else 1
        is_binding, _binding_committee = await user.is_binding_for_release(
            release.committee, self.__asf_uid, vote_round, project_key=release.project_key, caller_data=self.__data
        )
        vote_thread_mid = interaction.task_mid_get(latest_vote_task)
        if vote_thread_mid is None:
            return [], "No vote thread found."

        # Construct the reply email
        vote_result = latest_vote_task.result
        if vote_result is None:
            return [], "Vote task has not completed yet."
        if not isinstance(vote_result, results.VoteInitiate):
            return [], "Vote task result is not a VoteInitiate result."
        original_subject = vote_result.subject

        # Arguments for the task to cast a vote
        email_to: str = latest_vote_task.task_args["email_to"]
        email_cc: list[str] = latest_vote_task.task_args.get("email_cc", [])
        email_bcc: list[str] = latest_vote_task.task_args.get("email_bcc", [])
        email_sender = f"{self.__asf_uid}@apache.org"
        subject = f"Re: {original_subject}"
        body_text = format_vote_email_body(
            vote=vote,
            asf_uid=self.__asf_uid,
            fullname=fullname,
            is_binding=is_binding,
            comment=comment,
            potency_label=_vote_potency_label(release, is_binding, second_round=early_second_round),
        )
        in_reply_to = vote_thread_mid

        message_id = mail.message_id_create()
        task = sql.Task(
            status=sql.TaskStatus.QUEUED,
            task_type=sql.TaskType.MESSAGE_SEND,
            task_args=args.Send(
                email_sender=email_sender,
                email_to=email_to,
                subject=subject,
                body=body_text,
                in_reply_to=in_reply_to,
                email_cc=email_cc,
                email_bcc=email_bcc,
                message_id=message_id,
                footer_category=mail.MailFooterCategory.USER,
            ).as_task_args(),
            asf_uid=self.__asf_uid,
            project_key=release.project.key,
            version_key=release.version,
        )
        self.__data.add(task)
        if expected_vote_seq is not None:
            self.__data.add(
                sql.BallotPaper(
                    release_key=release.key,
                    vote_seq=expected_vote_seq,
                    vote_round=vote_round,
                    vote_mode=sql.VoteMode.EMAIL,
                    voter_asf_uid=self.__asf_uid,
                    voter_fullname=fullname,
                    choice=sql.VoteChoice(vote),
                    comment=comment,
                    is_binding_at_cast=is_binding,
                    revision_number_at_cast=str(release.safe_latest_revision_number),
                    receipt_message_id=message_id,
                )
            )
        await self.__data.flush()
        await self.__data.commit()

        return [email_to], ""

    async def __early_second_round_task(self, release: sql.Release, vote_seq: int | None) -> sql.Task | None:
        committee = release.committee
        if (committee is None) or (not committee.is_podling) or (release.podling_thread_id is not None):
            return None
        early_task = await interaction.release_early_second_round_task(release, self.__data)
        if (early_task is None) or (early_task.task_args.get("vote_seq") != vote_seq):
            return None
        return early_task


class FoundationAdmin(FoundationCommitter):
    def __init__(self, write: storage.Write, write_as: storage.WriteAsFoundationAdmin, data: db.Session):
        super().__init__(write, write_as, data)
        self.__write_as = write_as

    def presentations_bypass_set(self, enabled: bool) -> None:
        conf = config.get()
        previous = conf.PRESENTATIONS_VOTE_RESOLUTION_BYPASS
        if previous == enabled:
            return
        conf.PRESENTATIONS_VOTE_RESOLUTION_BYPASS = enabled
        self.__write_as.append_to_audit_log(asf_uid=self.__write_as.asf_uid, previous=previous, enabled=enabled)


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

    async def identify(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        asf_eid: str,
        voter_asf_uid: safe.AsfUid | None,
    ) -> None:
        checked_state = None
        if voter_asf_uid is not None:
            checked_state = await self.__check_identification(project_key, version_key, asf_eid, voter_asf_uid)
        release = await self.__email_vote_release(project_key, version_key, "identified")
        if (checked_state is not None) and (await self.__identification_state(release) != checked_state):
            raise storage.AccessError("The vote changed while ATR was checking it, please try again", status=409)
        via = sql.validate_instrumented_attribute
        if voter_asf_uid is None:
            await self.__data.execute(
                sqlmodel.delete(sql.VoteIdentification).where(
                    via(sql.VoteIdentification.release_key) == release.key,
                    via(sql.VoteIdentification.asf_eid) == asf_eid,
                )
            )
        else:
            await self.__data.merge(
                sql.VoteIdentification(
                    release_key=release.key, asf_eid=asf_eid, voter_asf_uid=str(voter_asf_uid), asf_uid=self.__asf_uid
                )
            )
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version_key=str(version_key),
            asf_eid=asf_eid,
            voter_asf_uid=str(voter_asf_uid) if (voter_asf_uid is not None) else None,
        )

    async def interpret(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        asf_eid: str,
        choice: sql.VoteChoice | None,
    ) -> None:
        release = await self.__email_vote_release(project_key, version_key, "interpreted")
        via = sql.validate_instrumented_attribute
        if choice is None:
            await self.__data.execute(
                sqlmodel.delete(sql.VoteInterpretation).where(
                    via(sql.VoteInterpretation.release_key) == release.key,
                    via(sql.VoteInterpretation.asf_eid) == asf_eid,
                )
            )
        else:
            await self.__data.merge(
                sql.VoteInterpretation(release_key=release.key, asf_eid=asf_eid, choice=choice, asf_uid=self.__asf_uid)
            )
        await self.__data.commit()
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            project_key=str(project_key),
            version_key=str(version_key),
            asf_eid=asf_eid,
            choice=choice,
        )

    async def start(  # noqa: C901
        self,
        email_to: str,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        vote_duration_choice: int,
        subject: str,
        body_data: str,
        asf_fullname: str,
        promote: bool = True,
        permitted_recipients: list[str] | None = None,
        email_cc: list[str] | None = None,
        email_bcc: list[str] | None = None,
        second_round_email_to: str | None = None,
        expected_vote_mode: sql.VoteMode | None = None,
        expected_automatic_vote_resolution: bool | None = None,
        expected_revision: safe.RevisionNumber | None = None,
        notify_when_finished: bool = False,
        automatic_resolve_when_finished: bool = False,
        automatic_publish_when_resolved: bool = False,
        automatic_publish_asf_uid: str | None = None,
        download_path_suffix: safe.RelPath | None = None,
        acknowledged_concerns: frozenset[str] = frozenset(),
        release_notes: str = "",
    ) -> sql.Task:
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            _project=True,
            _committee=True,
        ).demand(storage.AccessError("Release not found", status=404))
        storage.ensure_project_active(release.project)
        if release.expedited and (release.committee is not None) and release.committee.is_podling:
            raise storage.AccessError("Expedited releases are not available for podling projects", status=400)
        if promote:
            # Read before the write lock is taken, as it asks the staging repository what it holds
            await self.__write_as.distributions.staging_repositories_ensure_unchanged(safe.ReleaseKey(release.key))
            await self.__ensure_second_round_values(release, asf_fullname, vote_duration_choice, release_notes)
            await self.__data.begin_immediate()
        try:
            release_key = safe.ReleaseKey(release.key)
            if promote is True:
                # This verifies the state and sets the phase to RELEASE_CANDIDATE
                release, vote_seq, vote_mode, revision_number = await self.__write_as.release.start_vote_no_commit(
                    release_key,
                    expected_revision,
                    expected_vote_mode=expected_vote_mode,
                    promote=True,
                    acknowledged_concerns=acknowledged_concerns,
                )
            else:
                release, vote_seq, vote_mode, revision_number = await self.__write_as.release.start_vote_no_commit(
                    release.safe_key,
                    expected_revision,
                    promote=False,
                    expected_podling_thread_id=release.podling_thread_id,
                )
            committee = await self._committee_for_release(release)
            if committee is None:
                raise storage.AccessError(errors.RELEASE_NO_COMMITTEE, status=500)
            automatic_vote_resolution = committee.effective_automatic_vote_resolution
            if (not release.expedited) and (
                expected_automatic_vote_resolution not in (None, automatic_vote_resolution)
            ):
                raise storage.AccessError("The committee's voting changed, please refresh and try again", status=409)
            if release.expedited:
                email_to = f"private@{committee.list_domain}"
                email_cc = []
                email_bcc = []
                second_round_email_to = None
                vote_duration_choice = 0
                permitted_recipients = [email_to]
                notify_when_finished = False
                automatic_resolve_when_finished = False
                download_path_suffix = None
            elif promote and (vote_mode == sql.VoteMode.TRUSTED) and automatic_vote_resolution:
                automatic_resolve_when_finished = (not committee.is_podling) or (release.podling_thread_id is not None)
                automatic_publish_when_resolved = True
            elif promote and (vote_mode == sql.VoteMode.TRUSTED):
                if automatic_resolve_when_finished or automatic_publish_when_resolved:
                    raise storage.AccessError(
                        "This committee's streamlined voting has no automatic resolution, so the release manager"
                        " resolves the vote and publishes the release",
                        status=403,
                    )
                notify_when_finished = True
            if notify_when_finished and (vote_mode != sql.VoteMode.TRUSTED):
                raise storage.AccessError("Vote end reminders are only available with streamlined voting", status=403)
            if automatic_resolve_when_finished and (vote_mode != sql.VoteMode.TRUSTED):
                raise storage.AccessError(
                    "Automatic vote resolution is only available with streamlined voting", status=403
                )
            if automatic_resolve_when_finished and committee.is_podling and (release.podling_thread_id is None):
                raise storage.AccessError(
                    "Automatic vote resolution is not available for the first round of podling votes",
                    status=403,
                )
            if automatic_publish_when_resolved:
                if release.expedited:
                    raise storage.AccessError(
                        "Automatic SVN publish is not available for expedited releases", status=403
                    )
                if (vote_mode == sql.VoteMode.EMAIL) and (not self.__write.authorisation.is_member_of(committee.key)):
                    raise storage.AccessError("Automatic SVN publish requires a committee member initiator", status=403)
                if automatic_publish_asf_uid is None:
                    automatic_publish_asf_uid = self.__asf_uid
                # Lock the chosen suffix onto the release now as the single source of truth for publish and email
                release.download_path_suffix = str(download_path_suffix) if download_path_suffix is not None else ""
                self.__data.add(release)
            if permitted_recipients is None:
                permitted_recipients = util.permitted_podling_first_round_recipients(
                    self.__asf_uid,
                    committee.list_domain,
                    is_podling=committee.is_podling,
                    settings=await interaction.release_settings(release, self.__data),
                    dev_lists=await interaction.committee_dev_lists(committee, self.__data),
                )
            all_addrs = [email_to] + (email_cc or []) + (email_bcc or [])
            for addr in all_addrs:
                if addr not in permitted_recipients:
                    # This will be checked again by tasks/vote.py for extra safety
                    log.info(f"Invalid mailing list choice: {addr} not in {permitted_recipients}")
                    raise storage.AccessError("Invalid mailing list choice", status=403)

            if second_round_email_to is not None:
                second_round_permitted = util.permitted_podling_second_round_recipients(self.__asf_uid)
                if second_round_email_to not in second_round_permitted:
                    log.info(
                        "Invalid second round mailing list choice: "
                        f"{second_round_email_to} not in {second_round_permitted}"
                    )
                    raise storage.AccessError("Second round mailing list choice is not permitted", status=403)

            # TODO: We also need to store the duration of the vote
            # We can't allow resolution of the vote until the duration has elapsed
            # But we allow the user to specify in the form
            # And yet we also have ReleasePolicy.min_hours
            # Presumably this sets the default, and the form takes precedence?
            # ReleasePolicy.min_hours can also be 0, though

            # Create a task for vote initiation
            task = sql.Task(
                status=sql.TaskStatus.QUEUED,
                task_type=sql.TaskType.VOTE_INITIATE,
                task_args=args.Initiate(
                    release_key=release.key,
                    email_to=email_to,
                    vote_duration=vote_duration_choice,
                    initiator_id=self.__asf_uid,
                    initiator_fullname=asf_fullname,
                    subject=subject,
                    body=body_data,
                    vote_seq=vote_seq,
                    revision_number=revision_number,
                    email_cc=email_cc or [],
                    email_bcc=email_bcc or [],
                    second_round_email_to=second_round_email_to,
                    notify_when_finished=notify_when_finished,
                    automatic_resolve_when_finished=automatic_resolve_when_finished,
                    automatic_publish_when_resolved=automatic_publish_when_resolved,
                    automatic_publish_asf_uid=automatic_publish_asf_uid,
                    download_path_suffix=download_path_suffix,
                    release_notes=release_notes,
                ).model_dump(),
                asf_uid=self.__asf_uid,
                project_key=str(project_key),
                version_key=str(version_key),
            )
            self.__data.add(task)
            if promote:
                await self.__data.commit()
        except Exception:
            if promote:
                await self.__data.rollback()
            raise

        if promote:
            self.__write_as.append_to_audit_log(
                asf_uid=self.__asf_uid,
                release_key=release.key,
                revision_number=str(revision_number),
                vote_seq=vote_seq,
                vote_mode=vote_mode.value,
            )

        return task

    async def start_second_round(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        asf_fullname: str,
        expected_vote_seq: int,
    ) -> sql.Task:
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            phase=sql.ReleasePhase.RELEASE_CANDIDATE,
            _project=True,
            _committee=True,
            _project_release_policy=True,
        ).demand(storage.AccessError("Release not found", status=404))
        if (release.committee is None) or (not release.committee.is_podling) or (release.podling_thread_id is not None):
            raise storage.AccessError("Only a podling first round vote can start a second round vote", status=409)
        if release.effective_vote_mode != sql.VoteMode.EMAIL:
            raise storage.AccessError("A second round vote can only be started early for an email vote", status=409)
        if release.current_vote_seq != expected_vote_seq:
            raise storage.AccessError("The resolve form is stale, please refresh and try again", status=409)
        latest_vote_task = await interaction.release_current_vote_task(release, self.__data)
        archive_url = await self.__resolved_vote_thread_url(latest_vote_task)
        if (latest_vote_task is None) or (archive_url is None):
            raise storage.AccessError("The first round vote thread is not archived yet, please try later", status=409)
        body_template = (await construct.resolve_template(release, "start_vote")).body
        await self.__data.commit()
        await self.__data.begin_immediate()
        try:
            if await interaction.release_early_second_round_task(release, self.__data) is not None:
                raise storage.AccessError("The second round vote has already been started", status=409)
            task = await self.__queue_second_round(
                release,
                latest_vote_task,
                asf_fullname,
                archive_url.split("/")[-1],
                body_template,
            )
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            release_key=release.key,
            vote_seq=task.task_args["vote_seq"],
        )
        return task

    async def _committee_for_release(self, release: sql.Release) -> sql.Committee | None:
        project = await self.__data.project(key=release.project_key, _committee=True).get()
        if project is None:
            return None
        return project.committee

    async def resolve(  # noqa: C901
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        vote_result: Literal["passed", "failed", "cancelled"],
        asf_fullname: str,
        resolution_body: str,
        expected_vote_seq: int | None = None,
        expected_vote_mode: sql.VoteMode | None = None,
        automatic_resolve_when_finished: bool = False,
        notify_when_finished: bool = False,
        additional_cc: list[str] | None = None,
        additional_bcc: list[str] | None = None,
        early_reason: str = "",
        unattended: bool = False,
        result_subject: str | None = None,
    ) -> tuple[sql.Release, int | None, str, str | None]:
        security_override = isinstance(self, SecurityTeam)
        automatic_resolve_when_finished = automatic_resolve_when_finished and (not security_override)
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            phase=sql.ReleasePhase.RELEASE_CANDIDATE,
            _project=True,
            _committee=True,
            _release_policy=True,
            _project_release_policy=True,
        ).demand(storage.AccessError("Release not found", status=404))
        storage.ensure_project_active(release.project)
        if security_override:
            self.__write_as.append_to_audit_log(
                asf_uid=self.__asf_uid,
                project_key=str(project_key),
                version_key=release.version,
                revision_number=release.latest_revision_number,
                vote_seq=release.current_vote_seq,
                vote_result=vote_result,
                security_override_requested=True,
            )
            vote_task = await interaction.release_current_vote_task(release, self.__data)
            if (vote_task is None) or (interaction.task_mid_get(vote_task) is None):
                raise storage.AccessError("The vote has not been announced, so it cannot be forced", status=409)
        else:
            self.__write.ensure_release_writable(release)
        additional_cc, additional_bcc = await self.__result_additions(release, additional_cc, additional_bcc)
        if (expected_vote_mode is not None) and (release.effective_vote_mode != expected_vote_mode):
            raise storage.AccessError("The resolve form is stale, please refresh and try again", status=409)
        # Template fetched now and passed in to avoid fetches while holding the write lock
        second_round_body_template: str | None = None
        if (
            (vote_result == "passed")
            and (release.committee is not None)
            and release.committee.is_podling
            and (release.podling_thread_id is None)
        ):
            second_round_body_template = (await construct.resolve_template(release, "start_vote")).body
        podling_round_one_thread_id = None
        if release.effective_vote_mode == sql.VoteMode.TRUSTED:
            if (
                (vote_result == "passed")
                and (release.committee is not None)
                and release.committee.is_podling
                and (release.podling_thread_id is None)
            ):
                latest_vote_task = await interaction.release_current_vote_task(release, self.__data)
                archive_url = await self.__resolved_vote_thread_url(latest_vote_task)
                if archive_url is not None:
                    podling_round_one_thread_id = archive_url.split("/")[-1]
            await self.__data.rollback()
            return await self._resolve_trusted(
                project_key,
                version_key,
                vote_result,
                asf_fullname,
                resolution_body,
                expected_vote_seq,
                expected_vote_mode,
                podling_round_one_thread_id,
                second_round_body_template,
                automatic_resolve_when_finished=automatic_resolve_when_finished,
                notify_when_finished=notify_when_finished,
                additional_cc=additional_cc,
                additional_bcc=additional_bcc,
                early_reason=early_reason,
                unattended=unattended,
                result_subject=result_subject,
            )
        if (
            (expected_vote_seq is not None)
            and (release.current_vote_seq is not None)
            and (release.current_vote_seq != expected_vote_seq)
        ):
            raise storage.AccessError("The resolve form is stale, please refresh and try again", status=409)

        latest_vote_task = await interaction.release_current_vote_task(release, self.__data)
        if latest_vote_task is None:
            raise storage.AccessError("No vote task found, unable to send resolution message.", status=404)
        if release.committee is None:
            raise storage.AccessError("Project has no committee - Invalid state", status=500)
        voting_round = interaction.trusted_vote_round(release)

        completed_early_reason = None
        if (
            (vote_result != "cancelled")
            and (not security_override)
            and (not interaction.vote_pass_fail_allowed(latest_vote_task))
            and (not interaction.vote_resolution_bypass(release, self.__asf_uid))
        ):
            completed_early_reason = await self.__early_completion_reason(
                release.committee,
                release.project_key,
                voting_round,
                vote_result,
                interaction.vote_end_get(latest_vote_task),
                early_reason,
            )
            if not await self.__email_vote_passes(release, latest_vote_task):
                raise storage.AccessError(
                    "ATR could not confirm that this vote is passing, so it cannot be completed early",
                    status=409,
                )

        return await self.__resolve_release(
            project_key,
            release,
            voting_round,
            vote_result,
            latest_vote_task,
            asf_fullname,
            resolution_body,
            second_round_body_template=second_round_body_template,
            automatic_resolve_when_finished=automatic_resolve_when_finished,
            notify_when_finished=notify_when_finished,
            additional_cc=additional_cc,
            additional_bcc=additional_bcc,
            early_reason=completed_early_reason,
            result_subject=result_subject,
        )

    async def __resolve_release(
        self,
        project_key: safe.ProjectKey,
        release: sql.Release,
        voting_round: int | None,
        vote_result: Literal["passed", "failed", "cancelled"],
        latest_vote_task: sql.Task,
        asf_fullname: str,
        resolution_body: str,
        second_round_body_template: str | None = None,
        automatic_resolve_when_finished: bool = False,
        notify_when_finished: bool = False,
        additional_cc: list[str] | None = None,
        additional_bcc: list[str] | None = None,
        early_reason: str | None = None,
        result_subject: str | None = None,
    ) -> tuple[sql.Release, int | None, str, str | None]:
        security_override = isinstance(self, SecurityTeam)
        # Attach the existing release to the session
        release = await self.__data.merge(release)
        storage.ensure_project_active(release.project)
        # Update the release phase based on vote result
        extra_destination = None
        second_round_vote_seq = None
        second_round_vote_mode = None
        publish_enqueue_error: str | None = None
        if (voting_round == 1) and (vote_result == "passed"):
            try:
                # This is the first podling vote, by the PPMC and not the Incubator PMC
                # In this branch, we do not move to RELEASE_PREVIEW but keep everything the same
                # We only set the podling_thread_id to the thread_id of the vote thread
                # Then we automatically start the Incubator PMC vote
                # TODO: Note on the resolve vote page that resolving the Project PPMC vote starts the Incubator PMC vote
                archive_url = await self.__resolved_vote_thread_url(latest_vote_task)
                if archive_url is None:
                    raise storage.AccessError("No archive URL found for podling vote", status=404)
                thread_id = archive_url.split("/")[-1]
                await self.__data.commit()
                await self.__data.begin_immediate()
                second_round_task, adopted = await self.__pass_first_round(
                    release,
                    latest_vote_task,
                    asf_fullname,
                    thread_id,
                    second_round_body_template,
                    automatic_resolve_when_finished=automatic_resolve_when_finished,
                    notify_when_finished=notify_when_finished,
                )
                second_round_vote_seq = second_round_task.task_args["vote_seq"]
                if not isinstance(second_round_vote_seq, int):
                    raise storage.AccessError("Second round vote sequence is invalid", status=500)
                second_round_vote_mode = release.effective_vote_mode
                await self.__data.commit()
                await self.__data.refresh(release)
            except Exception:
                await self.__data.rollback()
                raise
            success_message = _first_round_pass_message(second_round_task, adopted)
        elif vote_result == "passed":
            vote_thread_url = await self.__resolved_vote_thread_url(latest_vote_task)
            await self._resolve_transition(
                release,
                expected_phase=sql.ReleasePhase.RELEASE_CANDIDATE,
                expected_podling_thread_id=release.podling_thread_id,
                new_phase=sql.ReleasePhase.RELEASE_PREVIEW,
                new_vote_mode=release.effective_vote_mode,
                new_vote_resolved=datetime.datetime.now(datetime.UTC),
                new_podling_thread_id=release.podling_thread_id,
                new_vote_thread_url=vote_thread_url,
            )
            await self.__data.commit()
            await self.__data.refresh(release)
            success_message = "Vote marked as passed"

            publish_enqueue_error = await self.__enqueue_automatic_svn_publish(
                project_key,
                release.safe_version_key,
                release.safe_latest_revision_number,
                latest_vote_task,
                release,
            )
            if (voting_round == 2) and (release.podling_thread_id is not None):
                round_one_email_address, round_one_message_id = await util.email_mid_from_thread_id(
                    release.podling_thread_id
                )
                extra_destination = (round_one_email_address, round_one_message_id)
        else:
            success_message = await self.__resolve_unsuccessful(release, voting_round, vote_result, latest_vote_task)

        error_message = await self.__send_resolution(
            release,
            vote_result,
            resolution_body,
            latest_vote_task,
            extra_destination=extra_destination,
            additional_cc=additional_cc,
            additional_bcc=additional_bcc,
            early_reason=early_reason,
            result_subject=result_subject,
        )
        if publish_enqueue_error is not None:
            if error_message is None:
                error_message = publish_enqueue_error
            else:
                error_message = f"{error_message}; {publish_enqueue_error}"
        # TODO: Could move this up before __send_resolution
        if (second_round_vote_seq is not None) and (second_round_vote_mode is not None):
            self.__write_as.append_to_audit_log(
                asf_uid=self.__asf_uid,
                release_key=release.key,
                project_key=str(project_key),
                version_key=release.version,
                revision_number=str(release.safe_latest_revision_number),
                vote_seq=second_round_vote_seq,
                vote_mode=second_round_vote_mode.value,
                vote_result=vote_result,
                voting_round=voting_round,
                second_round_vote_seq=second_round_vote_seq,
                early_reason=early_reason,
                security_override=security_override,
            )
        else:
            self.__write_as.append_to_audit_log(
                asf_uid=self.__asf_uid,
                project_key=str(project_key),
                version_key=release.version,
                vote_result=vote_result,
                voting_round=voting_round,
                early_reason=early_reason,
                security_override=security_override,
            )
        return release, voting_round, success_message, error_message

    async def __resolve_unsuccessful(
        self,
        release: sql.Release,
        voting_round: int | None,
        vote_result: Literal["passed", "failed", "cancelled"],
        latest_vote_task: sql.Task,
    ) -> str:
        first_round_thread_url = None
        if voting_round == 1:
            first_round_thread_url = await self.__resolved_vote_thread_url(latest_vote_task)
        subject_template = (await interaction.release_settings(release, self.__data)).policy_finish_vote_subject
        cancel_subject = construct.finish_vote_subject(subject_template, release.project, release.version, "cancelled")
        await self.__data.commit()
        await self.__data.begin_immediate()
        try:
            early_second_round_thread = await self.__early_second_round_thread(release, voting_round)
            # The vote_resolved property refers to when the vote succeeded only
            await self._resolve_transition(
                release,
                expected_phase=sql.ReleasePhase.RELEASE_CANDIDATE,
                expected_podling_thread_id=release.podling_thread_id,
                new_phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
                new_vote_mode=None,
                new_vote_resolved=None,
                new_podling_thread_id=None,
            )
            success_message = self.__cancel_early_second_round(
                release, early_second_round_thread, first_round_thread_url, vote_result, cancel_subject
            )
            await self.__data.commit()
        except Exception:
            await self.__data.rollback()
            raise
        await self.__data.refresh(release)
        return success_message

    def __queue_send(
        self,
        release: sql.Release,
        *,
        email_to: str,
        subject: str,
        body: str,
        in_reply_to: str,
        email_cc: list[str] | None = None,
        email_bcc: list[str] | None = None,
    ) -> sql.Task:
        return sql.Task(
            status=sql.TaskStatus.QUEUED,
            task_type=sql.TaskType.MESSAGE_SEND,
            task_args=args.Send(
                email_sender=f"{self.__asf_uid}@apache.org",
                email_to=email_to,
                subject=subject,
                body=body,
                in_reply_to=in_reply_to,
                email_cc=email_cc or [],
                email_bcc=email_bcc or [],
                footer_category=mail.MailFooterCategory.USER,
            ).as_task_args(),
            asf_uid=self.__asf_uid,
            project_key=release.project_key,
            version_key=release.version,
        )

    async def __result_additions(
        self, release: sql.Release, additional_cc: list[str] | None, additional_bcc: list[str] | None
    ) -> tuple[list[str], list[str]]:
        """The cc and bcc to add to the result, beyond the recipients of the vote."""
        if release.expedited:
            return [], []
        settings = await interaction.release_settings(release, self.__data)
        if (additional_cc is None) and (additional_bcc is None):
            # None means nobody picked (auto-resolve, API), so the stored defaults are used
            additional_cc, additional_bcc = interaction.vote_result_default_recipients(release, settings)
        cc = additional_cc or []
        bcc = additional_bcc or []
        if (release.committee is None) or (not (cc or bcc)):
            return cc, bcc
        permitted = util.lower_addresses(
            util.permitted_vote_result_recipients(
                self.__asf_uid,
                release.committee.list_domain,
                settings=settings,
                dev_lists=await interaction.committee_dev_lists(release.committee, self.__data),
            )
        )
        for address in (*cc, *bcc):
            if address.lower() not in permitted:
                raise storage.AccessError(f"Invalid recipient selection: {address}", status=400)
        return cc, bcc

    async def __send_resolution(
        self,
        release: sql.Release,
        resolution: str,
        body: str,
        latest_vote_task: sql.Task,
        extra_destination: tuple[str, str] | None = None,
        additional_cc: list[str] | None = None,
        additional_bcc: list[str] | None = None,
        early_reason: str | None = None,
        result_subject: str | None = None,
    ) -> str | None:
        project = await self.__data.project(key=release.project_key, _committee=True).demand(
            storage.AccessError(f"Project '{release.project_key}' not found.", status=404)
        )
        storage.ensure_project_active(project)
        vote_thread_mid = interaction.task_mid_get(latest_vote_task)
        if vote_thread_mid is None:
            return "No vote thread found, unable to send resolution message."
        if early_reason is not None:
            body = (
                f"{body.rstrip()}\n\nThis vote was completed before the end of its voting period,"
                f" for the following reason:\n\n{early_reason}\n"
            )

        # Reply into the original vote thread, reusing the recipients it went to
        # and merging in the resolver's additions (deduped case-insensitively).
        email_to: str = latest_vote_task.task_args["email_to"]
        email_cc: list[str] = latest_vote_task.task_args.get("email_cc", [])
        email_bcc: list[str] = latest_vote_task.task_args.get("email_bcc", [])
        seen = {addr.lower() for addr in [email_to, *email_cc, *email_bcc]}
        email_cc = _extend_unique(email_cc, additional_cc, seen)
        email_bcc = _extend_unique(email_bcc, additional_bcc, seen)

        # None means nobody wrote one (auto-resolve, API), so the project's template is used
        if result_subject is None:
            result_subject = (await interaction.release_settings(release, self.__data)).policy_finish_vote_subject
        subject = construct.finish_vote_subject(result_subject, project, release.version, resolution)
        tasks = [
            self.__queue_send(
                release,
                email_to=email_to,
                subject=subject,
                body=body,
                in_reply_to=vote_thread_mid,
                email_cc=email_cc,
                email_bcc=email_bcc,
            )
        ]
        # A passed podling second round is also replied into the round-one thread,
        # to its list only - we don't re-copy the second round's cc/bcc there.
        if extra_destination is not None:
            tasks.append(
                self.__queue_send(
                    release,
                    email_to=extra_destination[0],
                    subject=subject,
                    body=body,
                    in_reply_to=extra_destination[1],
                )
            )
        self.__data.add_all(tasks)
        await self.__data.flush()
        await self.__data.commit()
        return None

    async def _resolve_trusted(  # noqa: C901
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        vote_result: Literal["passed", "failed", "cancelled"],
        asf_fullname: str,
        resolution_body: str,
        expected_vote_seq: int | None,
        expected_vote_mode: sql.VoteMode | None,
        podling_round_one_thread_id: str | None,
        second_round_body_template: str | None,
        *,
        automatic_resolve_when_finished: bool = False,
        notify_when_finished: bool = False,
        additional_cc: list[str] | None = None,
        additional_bcc: list[str] | None = None,
        early_reason: str = "",
        unattended: bool = False,
        result_subject: str | None = None,
    ) -> tuple[sql.Release, int | None, str, str | None]:
        security_override = isinstance(self, SecurityTeam)
        completed_early_reason: str | None = None
        latest_vote_task: sql.Task | None = None
        second_round_vote_mode: sql.VoteMode | None = None
        second_round_vote_seq: int | None = None
        publish_enqueue_error: str | None = None
        await self.__data.begin_immediate()
        try:
            release = await self.__data.release(
                project_key=str(project_key),
                version=str(version_key),
                phase=sql.ReleasePhase.RELEASE_CANDIDATE,
                _project=True,
                _committee=True,
                _release_policy=True,
                _project_release_policy=True,
            ).demand(storage.AccessError("Release not found", status=404))
            if (expected_vote_mode is not None) and (expected_vote_mode != sql.VoteMode.TRUSTED):
                raise storage.AccessError("The resolve form is stale, please refresh and try again", status=409)
            if release.effective_vote_mode != sql.VoteMode.TRUSTED:
                raise storage.AccessError("Release does not use streamlined voting", status=409)
            if release.current_vote_seq is None:
                raise storage.AccessError("Vote serial is missing, please refresh and try again", status=409)
            if (expected_vote_seq is not None) and (release.current_vote_seq != expected_vote_seq):
                raise storage.AccessError("The resolve form is stale, please refresh and try again", status=409)
            if release.committee is None:
                raise storage.AccessError("Project has no committee - Invalid state", status=500)

            vote_seq = release.current_vote_seq
            voting_round = interaction.trusted_vote_round(release)

            latest_vote_task = await interaction.release_current_vote_task(release, self.__data)
            started_automatic = (latest_vote_task is not None) and bool(
                latest_vote_task.task_args.get("automatic_resolve_when_finished", False)
            )
            if unattended and (not release.expedited) and (not started_automatic):
                raise storage.AccessError(
                    "This vote did not start with automatic resolution, so the release manager must resolve it",
                    status=409,
                )
            vote_end = interaction.vote_end_get(latest_vote_task)
            resolution_bypass = security_override or interaction.vote_resolution_bypass(release, self.__asf_uid)
            if (
                (vote_result != "cancelled")
                and (vote_end is not None)
                and (not interaction.vote_pass_fail_allowed(latest_vote_task))
                and (not resolution_bypass)
            ):
                completed_early_reason = await self.__early_completion_reason(
                    release.committee, release.project_key, voting_round, vote_result, vote_end, early_reason
                )

            ballots = await interaction.ballots_for_resolution(release.key, vote_seq, self.__data)
            summary = await interaction.trusted_ballot_summary(release, ballots, self.__data)
            all_yes = tabulate.all_ballots_yes(summary)
            if unattended and (not release.expedited) and (vote_result == "passed") and (not all_yes):
                raise storage.AccessError(
                    "Somebody voted 0 or -1, so the release manager must resolve this vote", status=409
                )
            if (
                (vote_result == "passed")
                and (not tabulate.binding_vote_passes(summary.binding_votes_yes, summary.binding_votes_no))
                and (not resolution_bypass)
            ):
                binding_label, _non_binding_label = user.binding_terminology(voting_round)
                binding_label_inline = user.binding_label_inline(binding_label)
                raise storage.AccessError(
                    f"The ATR ballot record does not have enough {binding_label_inline} +1 votes to pass.",
                    status=409,
                )

            if (voting_round == 1) and (vote_result == "passed"):
                if latest_vote_task is None:
                    raise storage.AccessError("No vote task found, unable to start the Incubator vote.", status=404)
                if podling_round_one_thread_id is None:
                    raise storage.AccessError("No archive URL found for podling vote", status=404)
                second_round_task, adopted = await self.__pass_first_round(
                    release,
                    latest_vote_task,
                    asf_fullname,
                    podling_round_one_thread_id,
                    second_round_body_template,
                    automatic_resolve_when_finished=automatic_resolve_when_finished,
                    notify_when_finished=notify_when_finished,
                )
                second_round_vote_seq = second_round_task.task_args["vote_seq"]
                if not isinstance(second_round_vote_seq, int):
                    raise storage.AccessError("Second round vote sequence is invalid", status=500)
                second_round_vote_mode = release.effective_vote_mode
                await self.__data.commit()
                await self.__data.refresh(release)
                success_message = _first_round_pass_message(second_round_task, adopted)
            elif vote_result == "passed":
                vote_thread_url = await self.__resolved_vote_thread_url(latest_vote_task)
                await self._resolve_transition(
                    release,
                    expected_phase=sql.ReleasePhase.RELEASE_CANDIDATE,
                    expected_podling_thread_id=release.podling_thread_id,
                    new_phase=sql.ReleasePhase.RELEASE_PREVIEW,
                    new_vote_mode=release.effective_vote_mode,
                    new_vote_resolved=datetime.datetime.now(datetime.UTC),
                    new_podling_thread_id=release.podling_thread_id,
                    new_vote_thread_url=vote_thread_url,
                )
                await self.__data.commit()
                await self.__data.refresh(release)
                success_message = "Vote marked as passed"
            else:
                await self._resolve_transition(
                    release,
                    expected_phase=sql.ReleasePhase.RELEASE_CANDIDATE,
                    expected_podling_thread_id=release.podling_thread_id,
                    new_phase=sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT,
                    new_vote_mode=None,
                    new_vote_resolved=None,
                    new_podling_thread_id=None,
                )
                await self.__data.commit()
                await self.__data.refresh(release)
                success_message = f"Vote marked as {vote_result}"
        except Exception:
            await self.__data.rollback()
            raise

        extra_destination = None
        if (vote_result == "passed") and (voting_round != 1) and (release.expedited or all_yes):
            publish_enqueue_error = await self.__enqueue_automatic_svn_publish(
                project_key,
                release.safe_version_key,
                release.safe_latest_revision_number,
                latest_vote_task,
                release,
            )
        if (vote_result == "passed") and (voting_round == 2) and (release.podling_thread_id is not None):
            round_one_email_address, round_one_message_id = await util.email_mid_from_thread_id(
                release.podling_thread_id
            )
            extra_destination = (round_one_email_address, round_one_message_id)

        if latest_vote_task is None:
            error_message = "No vote task found, unable to send resolution message."
        else:
            error_message = await self.__send_resolution(
                release,
                vote_result,
                resolution_body,
                latest_vote_task,
                extra_destination=extra_destination,
                additional_cc=additional_cc,
                additional_bcc=additional_bcc,
                early_reason=completed_early_reason,
                result_subject=result_subject,
            )
        if publish_enqueue_error is not None:
            if error_message is None:
                error_message = publish_enqueue_error
            else:
                error_message = f"{error_message}; {publish_enqueue_error}"

        self.__write_as.append_to_audit_log(
            asf_uid=self.__asf_uid,
            release_key=release.key,
            project_key=str(project_key),
            version_key=release.version,
            revision_number=release.latest_revision_number,
            vote_result=vote_result,
            voting_round=voting_round,
            vote_seq=vote_seq,
            vote_mode=release.effective_vote_mode.value,
            trusted_binding_yes=summary.binding_votes_yes,
            trusted_binding_no=summary.binding_votes_no,
            trusted_binding_abstain=summary.binding_votes_abstain,
            trusted_non_binding_yes=summary.non_binding_votes_yes,
            trusted_non_binding_no=summary.non_binding_votes_no,
            trusted_non_binding_abstain=summary.non_binding_votes_abstain,
            second_round_vote_seq=second_round_vote_seq,
            second_round_vote_mode=second_round_vote_mode.value if (second_round_vote_mode is not None) else None,
            early_reason=completed_early_reason,
            security_override=security_override,
        )
        return release, voting_round, success_message, error_message

    async def __resolved_vote_thread_url(self, vote_task: sql.Task | None) -> str | None:
        # The thread only becomes linkable once its vote email is archived. The lookup is cached
        # and best effort, so a thread that isn't archived yet just leaves the release unlinked.
        if vote_task is None:
            return None
        task_mid = interaction.task_mid_get(vote_task)
        task_recipient = interaction.task_recipient_get(vote_task)
        return await self.__write_as.cache.get_message_archive_url(task_mid, task_recipient)

    async def _resolve_transition(
        self,
        release: sql.Release,
        *,
        expected_phase: sql.ReleasePhase,
        expected_podling_thread_id: str | None,
        new_phase: sql.ReleasePhase,
        new_vote_mode: sql.VoteMode | None,
        new_vote_resolved: datetime.datetime | None,
        new_podling_thread_id: str | None,
        new_vote_thread_url: str | None = None,
        new_current_vote_seq: int | None = None,
    ) -> None:
        via = sql.validate_instrumented_attribute
        stmt = sqlmodel.update(sql.Release).where(
            via(sql.Release.key) == release.key,
            via(sql.Release.phase) == expected_phase,
            via(sql.Release.current_vote_seq).is_not_distinct_from(release.current_vote_seq),
        )
        if expected_podling_thread_id is None:
            stmt = stmt.where(via(sql.Release.podling_thread_id).is_(None))
        else:
            stmt = stmt.where(via(sql.Release.podling_thread_id) == expected_podling_thread_id)
        now = datetime.datetime.now(datetime.UTC)
        release_activity_at = via(sql.Release.activity_at)
        activity_at_value = sqlalchemy.case(
            (release_activity_at > now, release_activity_at),
            else_=now,
        )
        notice_key_value = sqlalchemy.case(
            (release_activity_at > now, via(sql.Release.inactivity_notice_key)),
            else_=None,
        )
        if new_phase == sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT:
            stmt = stmt.values(voted_revision_number=None)
        if new_current_vote_seq is not None:
            stmt = stmt.values(current_vote_seq=new_current_vote_seq)
        result = await self.__data.execute(
            stmt.values(
                phase=new_phase,
                vote_mode=new_vote_mode,
                vote_resolved=new_vote_resolved,
                podling_thread_id=new_podling_thread_id,
                vote_thread_url=new_vote_thread_url,
                activity_at=activity_at_value,
                inactivity_notice_key=notice_key_value,
            )
        )
        if getattr(result, "rowcount", 0) != 1:
            await self.__data.rollback()
            raise storage.AccessError("The release state has changed, please refresh and try again", status=409)
        await self._cancel_pending_vote_followups(release)
        if new_phase == sql.ReleasePhase.RELEASE_PREVIEW:
            await self.__write_as.distributions.expect_for_release_no_commit(release.safe_key)

    async def _cancel_pending_vote_followups(self, release: sql.Release) -> None:
        # There is no CANCELLED status for tasks
        # The best alternatives are to either delete them, or mark them as FAILED
        # Deleting them is simpler, but then we have no record of the tasks
        # Therefore, although it's not exactly correct, we mark them as FAILED
        via = sql.validate_instrumented_attribute
        stmt = (
            sqlmodel.update(sql.Task)
            .where(
                via(sql.Task.task_type) == sql.TaskType.VOTE_END_NOTIFY,
                via(sql.Task.status) == sql.TaskStatus.QUEUED,
                via(sql.Task.project_key) == release.project.key,
                via(sql.Task.version_key) == release.version,
            )
            .values(
                status=sql.TaskStatus.FAILED,
                completed=datetime.datetime.now(datetime.UTC),
                error="Vote resolved before reminder fired",
            )
        )
        await self.__data.execute(stmt)
        auto_resolve_stmt = (
            sqlmodel.update(sql.Task)
            .where(
                via(sql.Task.task_type) == sql.TaskType.VOTE_AUTO_RESOLVE,
                via(sql.Task.status) == sql.TaskStatus.QUEUED,
                via(sql.Task.project_key) == release.project.key,
                via(sql.Task.version_key) == release.version,
            )
            .values(
                status=sql.TaskStatus.FAILED,
                completed=datetime.datetime.now(datetime.UTC),
                error="Vote resolved before auto-resolution fired",
            )
        )
        await self.__data.execute(auto_resolve_stmt)

    def __cancel_early_second_round(
        self,
        release: sql.Release,
        early_second_round_thread: tuple[str, str] | None,
        first_round_thread_url: str | None,
        vote_result: Literal["passed", "failed", "cancelled"],
        subject: str,
    ) -> str:
        if early_second_round_thread is None:
            return f"Vote marked as {vote_result}"
        email_to, in_reply_to = early_second_round_thread
        outcome = "failed" if (vote_result == "failed") else "was cancelled"
        body = f"The PPMC vote on this release candidate {outcome}, so this Incubator PMC vote is cancelled.\n"
        if first_round_thread_url is not None:
            body += f"\nThe PPMC vote thread is archived at:\n\n  {first_round_thread_url}\n"
        self.__data.add(
            self.__queue_send(
                release,
                email_to=email_to,
                subject=subject,
                body=body,
                in_reply_to=in_reply_to,
            )
        )
        return f"First round vote {outcome}. The second round vote already running on {email_to} was cancelled too"

    async def __check_identification(
        self, project_key: safe.ProjectKey, version_key: safe.VersionKey, asf_eid: str, voter_asf_uid: safe.AsfUid
    ) -> tuple[int | None, frozenset[tuple[str, str]]]:
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            phase=sql.ReleasePhase.RELEASE_CANDIDATE,
            _project=True,
            _committee=True,
            _release_policy=True,
            _project_release_policy=True,
        ).demand(storage.AccessError("Release not found", status=404))
        self.__ensure_email_vote_editable(release, "identified")
        state = await self.__identification_state(release)
        vote_task = await interaction.release_current_vote_task(release, self.__data)
        details = await self.__email_vote_details(release, vote_task, dict(state[1]))
        await self.__data.rollback()
        if details is None:
            raise storage.AccessError(
                "ATR could not read the vote thread, so it cannot check this identification", status=503
            )
        if asf_eid not in {vote.asf_eid for vote in details.votes.values()}:
            raise storage.AccessError("This email is not a vote in the current tally", status=409)
        other_vote = details.votes.get(str(voter_asf_uid))
        if (other_vote is not None) and (other_vote.asf_eid != asf_eid):
            raise storage.AccessError(
                f"{voter_asf_uid} already has a vote in this tally, so this email cannot be identified as theirs",
                status=409,
            )
        return state

    async def __early_completion_reason(
        self,
        committee: sql.Committee,
        project_key: str,
        voting_round: int | None,
        vote_result: Literal["passed", "failed", "cancelled"],
        vote_end: datetime.datetime | None,
        early_reason: str,
    ) -> str:
        reason = early_reason.strip()
        if project_key in registry.TOOLING_PRESIDENTS_COMMITTEE_PROJECTS:
            reason = constants.PRESIDENTS_COMMITTEE_EARLY_VOTE_REASON
        if (vote_result != "passed") or (vote_end is None):
            raise storage.AccessError(
                "The vote cannot be resolved before the voting period has ended unless it is cancelled.",
                status=409,
            )
        if not reason:
            raise storage.AccessError(
                "A reason is required to complete a vote before the voting period has ended", status=409
            )
        if len(reason) > constants.EARLY_VOTE_REASON_MAX_LENGTH:
            raise storage.AccessError(
                f"The early completion reason must be at most {constants.EARLY_VOTE_REASON_MAX_LENGTH} characters",
                status=400,
            )
        is_binding, _binding_committee = await user.is_binding_for_release(
            committee, self.__asf_uid, voting_round, project_key=project_key, caller_data=self.__data
        )
        if not is_binding:
            raise storage.AccessError("Only binding voters can complete this vote early", status=403)
        return reason

    async def __early_second_round_thread(
        self, release: sql.Release, voting_round: int | None
    ) -> tuple[str, str] | None:
        if voting_round != 1:
            return None
        early_task = await interaction.release_early_second_round_task(release, self.__data)
        if early_task is None:
            return None
        early_mid = interaction.task_mid_get(early_task)
        if early_mid is None:
            raise storage.AccessError(
                "The second round vote email is still being sent, please try again in a minute", status=409
            )
        return early_task.task_args["email_to"], early_mid

    async def __email_vote_details(
        self, release: sql.Release, vote_task: sql.Task | None, identifications: dict[str, str] | None = None
    ) -> models.tabulate.VoteDetails | None:
        archive_url = await self.__resolved_vote_thread_url(vote_task)
        if archive_url is None:
            return None
        thread_id = archive_url.split("/")[-1]
        try:
            committee = await tabulate.vote_committee(thread_id, release)
            return await tabulate.vote_details(committee, thread_id, release, identifications=identifications)
        except util.FetchError, ValueError:
            return None

    async def __email_vote_passes(self, release: sql.Release, vote_task: sql.Task) -> bool:
        details = await self.__email_vote_details(release, vote_task)
        return (details is not None) and details.passed

    async def __email_vote_release(
        self, project_key: safe.ProjectKey, version_key: safe.VersionKey, verb: str
    ) -> sql.Release:
        await self.__data.begin_immediate()
        self.__data.expire_all()
        release = await self.__data.release(
            project_key=str(project_key),
            version=str(version_key),
            phase=sql.ReleasePhase.RELEASE_CANDIDATE,
            _project_release_policy=True,
        ).demand(storage.AccessError("Release not found", status=404))
        self.__ensure_email_vote_editable(release, verb)
        return release

    async def __enqueue_automatic_svn_publish(
        self,
        project_key: safe.ProjectKey,
        version_key: safe.VersionKey,
        revision_number: safe.RevisionNumber,
        vote_task_with_publish_options: sql.Task | None,
        release: sql.Release,
    ) -> str | None:
        security_override = isinstance(self, SecurityTeam)
        if vote_task_with_publish_options is None:
            return None
        if (not security_override) and (
            not bool(vote_task_with_publish_options.task_args.get("automatic_publish_when_resolved", False))
        ):
            return None
        try:
            download_path_suffix_raw = vote_task_with_publish_options.task_args.get("download_path_suffix")
            download_path_suffix = (
                safe.RelPath(download_path_suffix_raw) if isinstance(download_path_suffix_raw, str) else None
            )
            if security_override:
                download_path_suffix = await construct.effective_download_path_suffix(release)
            publisher_asf_uid = vote_task_with_publish_options.task_args.get("automatic_publish_asf_uid")
            if not isinstance(publisher_asf_uid, str):
                publisher_asf_uid = vote_task_with_publish_options.task_args.get("initiator_id")
            if not isinstance(publisher_asf_uid, str):
                publisher_asf_uid = self.__asf_uid
            await self.__write_as.release.publish_to_svn(
                project_key,
                version_key,
                revision_number,
                download_path_suffix,
                publisher_asf_uid=publisher_asf_uid,
            )
        except Exception as exc:
            log.warning(f"Automatic SVN publish enqueue skipped for {project_key!s} {version_key!s}: {exc}")
            await self.__data.refresh(release)
            await self.__data.refresh(vote_task_with_publish_options)
            return f"Automatic SVN publish was not queued: {exc}"
        return None

    def __ensure_email_vote_editable(self, release: sql.Release, verb: str) -> None:
        storage.ensure_project_active(release.project)
        self.__write.ensure_release_writable(release)
        if release.effective_vote_mode != sql.VoteMode.EMAIL:
            raise storage.AccessError(f"Votes can only be {verb} in Email mode", status=409)

    async def __ensure_second_round_values(
        self, release: sql.Release, asf_fullname: str, vote_duration: int, release_notes: str
    ) -> None:
        """Refuse a podling's first round if its second round email couldn't be built.

        The second round email comes from the template, and nobody sees it before it is sent.
        """
        committee = release.committee
        if (committee is None) or (not committee.is_podling) or (release.podling_thread_id is not None):
            return
        subject_template = await construct.start_vote_subject_default(
            release.safe_project_key, release.safe_version_key
        )
        body_template = (await construct.resolve_template(release, "start_vote")).body
        options = construct.StartVoteOptions(
            asfuid=self.__asf_uid,
            fullname=asf_fullname,
            project_key=release.safe_project_key,
            version_key=release.safe_version_key,
            revision_number=release.safe_latest_revision_number,
            vote_duration=vote_duration,
            release_notes=release_notes,
        )
        try:
            await construct.start_vote_subject_and_body(subject_template, body_template, options)
        except construct.NoValueError as e:
            message = f"The second round vote email is built from the project's templates. {e}"
            raise storage.AccessError(message, status=409) from e

    async def __identification_state(self, release: sql.Release) -> tuple[int | None, frozenset[tuple[str, str]]]:
        identifications = await self.__data.vote_identification(release_key=release.key).all()
        return release.current_vote_seq, frozenset(
            (identification.asf_eid, identification.voter_asf_uid) for identification in identifications
        )

    async def __pass_first_round(
        self,
        release: sql.Release,
        latest_vote_task: sql.Task,
        asf_fullname: str,
        thread_id: str,
        second_round_body_template: str | None,
        *,
        automatic_resolve_when_finished: bool,
        notify_when_finished: bool,
    ) -> tuple[sql.Task, bool]:
        early_second_round_task = await interaction.release_early_second_round_task(release, self.__data)
        if (early_second_round_task is not None) and (early_second_round_task.status != sql.TaskStatus.COMPLETED):
            raise storage.AccessError(
                "The second round vote email is still being sent, please try again in a minute", status=409
            )
        await self._resolve_transition(
            release,
            expected_phase=sql.ReleasePhase.RELEASE_CANDIDATE,
            expected_podling_thread_id=None,
            new_phase=sql.ReleasePhase.RELEASE_CANDIDATE,
            new_vote_mode=release.effective_vote_mode,
            new_vote_resolved=None,
            new_podling_thread_id=thread_id,
            new_current_vote_seq=(
                early_second_round_task.task_args["vote_seq"] if (early_second_round_task is not None) else None
            ),
        )
        await self.__data.refresh(release)
        if early_second_round_task is None:
            task = await self.__queue_second_round(
                release,
                latest_vote_task,
                asf_fullname,
                thread_id,
                second_round_body_template,
                automatic_resolve_when_finished=automatic_resolve_when_finished,
                notify_when_finished=notify_when_finished,
            )
            return task, False
        if isinstance(self, SecurityTeam):
            early_second_round_task.task_args = {
                **early_second_round_task.task_args,
                "automatic_publish_when_resolved": False,
            }
        return early_second_round_task, True

    async def __queue_second_round(
        self,
        release: sql.Release,
        latest_vote_task: sql.Task,
        asf_fullname: str,
        thread_id: str,
        second_round_body_template: str | None,
        *,
        automatic_resolve_when_finished: bool = False,
        notify_when_finished: bool = False,
    ) -> sql.Task:
        security_override = isinstance(self, SecurityTeam)
        incubator_vote_address = (
            latest_vote_task.task_args.get("second_round_email_to") or util.INCUBATOR_GENERAL_ADDRESS
        )
        if not release.project.committee:
            raise storage.AccessError("Project has no committee - Invalid state", status=500)
        revision_number = release.latest_revision_number
        if revision_number is None:
            raise storage.AccessError("Release has no revision number - Invalid state", status=500)
        vote_duration = latest_vote_task.task_args["vote_duration"]
        subject_template = await construct.start_vote_subject_default(
            release.safe_project_key, release.safe_version_key
        )
        body_template = second_round_body_template
        if body_template is None:
            raise storage.AccessError("Second round vote template was not resolved", status=500)
        options = construct.StartVoteOptions(
            asfuid=self.__asf_uid,
            fullname=asf_fullname,
            project_key=release.safe_project_key,
            version_key=release.safe_version_key,
            revision_number=release.safe_latest_revision_number,
            vote_duration=vote_duration,
            first_round_thread_id=thread_id,
            release_notes=latest_vote_task.task_args.get("release_notes", ""),
        )
        # A first round that has passed isn't held up by a variable with no value
        missing: list[str] = []
        subject_data, body_data = await construct.start_vote_subject_and_body(
            subject_template, body_template, options, missing
        )
        if missing:
            message = (
                f"The second round vote email for {release.project_key} {release.version} will be sent"
                f" with nothing in place of: {', '.join(missing)}"
            )
            await self.__data.execute(sql.notification_insert(self.__asf_uid, message, sql.NotificationLevel.WARNING))
        carried_publish_when_resolved = (not security_override) and bool(
            latest_vote_task.task_args.get("automatic_publish_when_resolved", False)
        )
        carried_publish_asf_uid = latest_vote_task.task_args.get("automatic_publish_asf_uid")
        if not isinstance(carried_publish_asf_uid, str):
            carried_publish_asf_uid = latest_vote_task.task_args.get("initiator_id")
        if not isinstance(carried_publish_asf_uid, str):
            carried_publish_asf_uid = self.__asf_uid
        carried_download_path_suffix_raw = latest_vote_task.task_args.get("download_path_suffix")
        carried_download_path_suffix = (
            safe.RelPath(carried_download_path_suffix_raw)
            if isinstance(carried_download_path_suffix_raw, str)
            else None
        )
        return await self.start(
            email_to=incubator_vote_address,
            permitted_recipients=[incubator_vote_address],
            project_key=release.safe_project_key,
            version_key=release.safe_version_key,
            asf_fullname=asf_fullname,
            vote_duration_choice=vote_duration,
            subject=subject_data,
            body_data=body_data,
            promote=False,
            expected_revision=release.safe_latest_revision_number,
            automatic_resolve_when_finished=automatic_resolve_when_finished,
            notify_when_finished=notify_when_finished,
            automatic_publish_when_resolved=carried_publish_when_resolved,
            automatic_publish_asf_uid=carried_publish_asf_uid,
            download_path_suffix=carried_download_path_suffix,
        )

    # def __committee_member_or_admin(self, committee: sql.Committee, asf_uid: str) -> None:
    #     if not (user.is_committee_member(committee, asf_uid) or user.is_admin(asf_uid)):
    #         raise storage.AccessError("You do not have permission to perform this action")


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


class SecurityTeam(ReleaseManager):
    def __init__(
        self,
        write: storage.Write,
        write_as: storage.WriteAsReleaseManager,
        data: db.Session,
        committee_key: str,
    ):
        if not write.authorisation.is_member_of(constants.SECURITY_COMMITTEE_KEY):
            raise storage.AccessError("Not a member of the ASF Security Team", status=403)
        super().__init__(write, write_as, data, committee_key)


def format_vote_email_body(
    vote: str,
    asf_uid: str,
    fullname: str,
    is_binding: bool,
    comment: str = "",
    potency_label: str | None = None,
) -> str:
    """Format the body of a vote email.

    Args:
        vote: The vote value (+1, 0, or -1)
        asf_uid: The ASF user ID of the voter
        fullname: The full name of the voter
        is_binding: Whether this is a binding vote (PMC member)
        comment: Optional comment to include

    Returns:
        The formatted email body text
    """
    # audit_guidance all email is sent through `atr.mail` which handles validation
    if potency_label is not None:
        body = [f"{vote} ({potency_label}) ({asf_uid}) {fullname}"]
    elif is_binding:
        body = [f"{vote} (binding) ({asf_uid}) {fullname}"]
    else:
        body = [f"{vote} (non-binding) ({asf_uid}) {fullname}"]
    if comment:
        body.append(f"{comment}")
        # Only include the signature if there is a comment
        body.append(f"-- \n{fullname} ({asf_uid})")
    return "\n\n".join(body)


def _extend_unique(addresses: list[str], additions: list[str] | None, seen: set[str]) -> list[str]:
    result = list(addresses)
    for address in additions or []:
        if address.lower() not in seen:
            result.append(address)
            seen.add(address.lower())
    return result


def _first_round_pass_message(second_round_task: sql.Task, adopted: bool) -> str:
    email_to = second_round_task.task_args["email_to"]
    if adopted:
        return f"First round vote marked as passed. The second round vote already running on {email_to} is now current"
    return f"First round vote marked as passed, and second round vote started (sent to {email_to})"


def _vote_potency_label(release: sql.Release, is_binding: bool, *, second_round: bool = False) -> str | None:
    committee = release.committee
    if (not second_round) and (committee is not None) and committee.is_podling and (release.podling_thread_id is None):
        return "PPMC-binding" if is_binding else "non-binding"
    if is_binding:
        return "binding"
    return None
