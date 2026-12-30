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

import pydantic
import pytest

import atr.construct as construct
import atr.models.api as api
import atr.models.sql as sql
import atr.shared.projects as projects
import atr.shared.resolve as resolve

_FINISH_BASE = {
    "csrf_token": "x",
    "variant": "finish",
    "project_key": "test",
    "announce_release_subject": "[ANNOUNCE] {{PROJECT_NAME}} {{VERSION}} released",
    "announce_release_template": "{{DOWNLOAD_URL}}\n{{PODLING_DISCLAIMER}}",
}

_VOTE_BASE = {
    "csrf_token": "x",
    "variant": "vote",
    "project_key": "test",
    "email_cc": [],
    "email_bcc": [],
    "min_hours": 72,
    "release_checklist": "Check {{PROJECT_NAME}} {{VERSION}}",
    "vote_comment_template": "",
    "start_vote_subject": "[VOTE] Release {{PROJECT_NAME}} {{VERSION}}",
    "start_vote_template": "The vote is open for {{DURATION}} hours.",
    "finish_vote_subject": "[RESULT] [VOTE] Release {{PROJECT_NAME}} {{VERSION}} {{RESOLUTION}}",
    "finish_vote_template": "The vote {{OUTCOME}}.\n{{ATR_TALLY}}",
}


def _subject_project() -> sql.Project:
    committee = sql.Committee(key="maven", name="Maven Committee")
    return sql.Project(key="maven", name="Apache Maven", committee=committee)


def test_finish_policy_form_validates_template_variables() -> None:
    projects.FinishPolicyForm.model_validate(_FINISH_BASE)
    with pytest.raises(pydantic.ValidationError, match="Unknown template variable: DISCLAIMER"):
        projects.FinishPolicyForm.model_validate(_FINISH_BASE | {"announce_release_template": "{{DISCLAIMER}}"})


def test_finish_vote_body_substitutes_major_version() -> None:
    body = construct.finish_vote_body(
        "Maven {{MAJOR_VERSION}}.x: {{VERSION}}",
        {
            "ATR_TALLY": "",
            "COMMITTEE": "Maven",
            "MAJOR_VERSION": construct.major_version("4.0.0-rc-5"),
            "OUTCOME": "passed",
            "PROJECT_NAME": "Maven",
            "VERSION": "4.0.0-rc-5",
            "YOUR_ASF_ID": "x",
            "YOUR_FULL_NAME": "X",
        },
    )
    assert body == "Maven 4.x: 4.0.0-rc-5"


def test_finish_vote_subject_fills_in_resolution_in_capitals() -> None:
    subject = construct.finish_vote_subject(
        "[RESULT] {{COMMITTEE}} {{PROJECT_NAME}} {{VERSION}} {{RESOLUTION}}", _subject_project(), "4.0.0", "passed"
    )
    assert subject == "[RESULT] Maven Committee Maven 4.0.0 PASSED"


def test_finish_vote_subject_keeps_resolution_until_one_is_picked() -> None:
    project = _subject_project()
    subject = construct.finish_vote_subject(project.policy_finish_vote_subject, project, "4.0.0", "")
    assert subject == "[RESULT] [VOTE] Release Maven 4.0.0 {{RESOLUTION}}"
    # The writer runs the same template again once the result is known
    assert construct.finish_vote_subject(subject, project, "4.0.0", "failed") == (
        "[RESULT] [VOTE] Release Maven 4.0.0 FAILED"
    )


def test_major_version_accepted_in_every_email_template() -> None:
    for names in (
        construct.ANNOUNCE_SUBJECT_VARIABLE_NAMES,
        construct.ANNOUNCE_VARIABLE_NAMES,
        construct.CHECKLIST_VARIABLE_NAMES,
        construct.FINISH_VOTE_SUBJECT_VARIABLE_NAMES,
        construct.FINISH_VOTE_VARIABLE_NAMES,
        construct.VOTE_SUBJECT_VARIABLE_NAMES,
        construct.VOTE_VARIABLE_NAMES,
    ):
        assert construct.unknown_template_variables("{{MAJOR_VERSION}}", names) == []


def test_unknown_template_variables() -> None:
    names = construct.ANNOUNCE_SUBJECT_VARIABLE_NAMES
    assert construct.unknown_template_variables("{{PROJECT_NAME}} {{VERSION}}", names) == []
    unknown = construct.unknown_template_variables("{{ZEBRA}} {{APPLE}} {{version}}", names)
    assert unknown == ["APPLE", "ZEBRA", "version"]


def test_validate_template_variables() -> None:
    names = construct.ANNOUNCE_SUBJECT_VARIABLE_NAMES
    assert (
        construct.validate_template_variables("{{PROJECT_NAME}} {{VERSION}}", names) == "{{PROJECT_NAME}} {{VERSION}}"
    )
    with pytest.raises(ValueError, match="Unknown template variable: DISCLAIMER"):
        construct.validate_template_variables("{{DISCLAIMER}}", names)
    with pytest.raises(ValueError, match="Unknown template variables: BAD, WORSE"):
        construct.validate_template_variables("{{BAD}} {{WORSE}}", names)


def test_commit_paragraph_is_accepted_but_not_listed() -> None:
    listed = {name for name, _description in construct.vote_template_variables()}

    assert "COMMIT_PARAGRAPH" not in listed
    assert "COMMIT" in listed
    projects.VotePolicyForm.model_validate(_VOTE_BASE | {"start_vote_template": "{{COMMIT_PARAGRAPH}}"})


def test_vote_policy_form_validates_template_variables() -> None:
    projects.VotePolicyForm.model_validate(_VOTE_BASE)
    projects.VotePolicyForm.model_validate(_VOTE_BASE | {"start_vote_template": "{{FIRST_ROUND_THREAD}}"})
    projects.VotePolicyForm.model_validate(_VOTE_BASE | {"start_vote_template": "{{RELEASE_NOTES}}"})
    with pytest.raises(pydantic.ValidationError, match="Unknown template variables: BAD, WORSE"):
        projects.VotePolicyForm.model_validate(_VOTE_BASE | {"start_vote_template": "{{BAD}} {{WORSE}}"})
    # The body's OUTCOME is a phrase, so the subject has RESOLUTION instead
    with pytest.raises(pydantic.ValidationError, match="Unknown template variable: OUTCOME"):
        projects.VotePolicyForm.model_validate(_VOTE_BASE | {"finish_vote_subject": "{{OUTCOME}}"})


@pytest.mark.parametrize("subject", ["Result\r\nBcc: someone@example.org", "Result\nsecond line"])
def test_finish_vote_subject_must_be_on_one_line(subject: str) -> None:
    with pytest.raises(pydantic.ValidationError, match="Email subject must be on one line"):
        projects.VotePolicyForm.model_validate(_VOTE_BASE | {"finish_vote_subject": subject})
    with pytest.raises(pydantic.ValidationError, match="Email subject must be on one line"):
        api.PolicyUpdateArgs(project="test", finish_vote_subject=subject)
    for form_cls, fields in (
        (resolve.SubmitForm, {"variant": "submit", "vote_result": "Passed"}),
        (resolve.CancelSubmitForm, {"variant": "cancel_submit", "confirm_cancel": "CONFIRM"}),
    ):
        with pytest.raises(pydantic.ValidationError, match="Email subject must be on one line"):
            form_cls.model_validate({"csrf_token": "x", "email_body": "body", "result_subject": subject, **fields})
