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

import atr.config as config
import atr.construct as construct
import atr.mail as mail
import atr.models.args as args
import atr.models.sql as sql


def _notification(detected: bool = False, superseded_draft: bool = False) -> args.Send:
    committee = sql.Committee(name="Apache Example", key="example")
    project = sql.Project(name="Apache Example", key="example")
    released = datetime.datetime(2026, 7, 3, 12, 0, 0, tzinfo=datetime.UTC)
    return construct.release_notification(
        committee, project, "1.2.3", released, detected=detected, superseded_draft=superseded_draft
    )


def test_release_notification_goes_to_the_releases_list_from_noreply():
    send = _notification()

    assert send.email_to == "releases@tooling.apache.org"
    assert send.email_sender == mail.NOREPLY_EMAIL_ADDRESS
    assert send.footer_category == mail.MailFooterCategory.AUTO


def test_release_notification_subject_names_committee_project_and_version():
    send = _notification()

    assert send.subject == "Apache Example Released Example 1.2.3"


def test_release_notification_body_carries_the_version_and_a_catalogue_link():
    send = _notification()

    assert "1.2.3" in send.body
    assert "example" in send.body
    assert "catalog" in send.body


def test_detected_release_is_named_in_the_subject():
    send = _notification(detected=True)

    assert send.subject == "Detected release: Example 1.2.3"


def test_a_detected_release_states_not_managed():
    send = _notification(detected=True)

    assert "it was not published through ATR" in send.body


def test_managed_release_not_detected_text():
    send = _notification()

    assert "detected" not in send.body.lower()


def test_superseding_a_draft_states_the_draft_was_removed():
    send = _notification(detected=True, superseded_draft=True)

    assert "has been removed in favour of the published release" in send.body


def _warning() -> args.Send:
    committee = sql.Committee(name="Apache Example", key="example")
    project = sql.Project(name="Apache Example", key="example")
    released = datetime.datetime(2026, 11, 3, 12, 0, 0, tzinfo=datetime.UTC)
    return construct.unmanaged_release_warning(committee, project, "1.2.3", released)


def test_unmanaged_warning_goes_to_the_committee_private_list_in_production(monkeypatch):
    monkeypatch.setattr(config.get(), "ATR_STATUS", "PRODUCTION")
    send = _warning()

    assert send.email_to == "private@example.apache.org"
    assert send.email_cc == ["private@tooling.apache.org"]
    assert send.email_sender == mail.NOREPLY_EMAIL_ADDRESS
    assert send.footer_category == mail.MailFooterCategory.AUTO


def test_unmanaged_warning_goes_only_to_the_security_list_outside_production(monkeypatch):
    monkeypatch.setattr(config.get(), "ATR_STATUS", "ALPHA")
    send = _warning()

    assert send.email_to == "private@tooling.apache.org"
    assert send.email_cc == []


def test_unmanaged_warning_subject_and_body_say_what_happened():
    send = _warning()

    assert send.subject == "Unmanaged release: Example 1.2.3"
    assert "not through ATR" in send.body
    assert "The previous Example release went through ATR" in send.body
    assert "possible compromise" in send.body
    assert "example" in send.body


def test_a_release_that_supersedes_no_draft_does_not_mention_a_removed_draft():
    send = _notification(detected=True)

    assert "removed" not in send.body.lower()
