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

from typing import Annotated, Literal

import atr.constants as constants
import atr.form as form
import atr.models.sql as sql

type ADD_RELEASE_MANAGER = Literal["add_release_manager"]
type DISOWN_UNCATALOGUED = Literal["disown_uncatalogued"]
type FILE_UNCATALOGUED = Literal["file_uncatalogued"]
type REMOVE_RELEASE_MANAGER = Literal["remove_release_manager"]
type REQUEST_VOTE_MODE = Literal["request_vote_mode"]
type SET_GITHUB_UPLOADS = Literal["set_github_uploads"]


class AddReleaseManagerForm(form.Form):
    variant: ADD_RELEASE_MANAGER = form.value(ADD_RELEASE_MANAGER)
    committee_key: str = form.label("Committee name", widget=form.Widget.HIDDEN)
    asf_uid: str = form.label("ASF UID", widget=form.Widget.HIDDEN)


class DisownUncataloguedForm(form.Form):
    variant: DISOWN_UNCATALOGUED = form.value(DISOWN_UNCATALOGUED)
    committee_key: str = form.label("Committee name", widget=form.Widget.HIDDEN)
    area: str = form.label("Dist area", widget=form.Widget.HIDDEN)
    subproject: str = form.label("Name", default="", widget=form.Widget.HIDDEN)


class FileUncataloguedForm(form.Form):
    variant: FILE_UNCATALOGUED = form.value(FILE_UNCATALOGUED)
    committee_key: str = form.label("Committee name", widget=form.Widget.HIDDEN)
    area: str = form.label("Dist area", widget=form.Widget.HIDDEN)
    subproject: str = form.label("Name", default="", widget=form.Widget.HIDDEN)
    project_key: str = form.label("Project", "An existing project's key, or empty for a new project.", default="")
    display_name: str = form.label("New project name", "Used only when no existing project is chosen.", default="")


class RemoveReleaseManagerForm(form.Form):
    variant: REMOVE_RELEASE_MANAGER = form.value(REMOVE_RELEASE_MANAGER)
    committee_key: str = form.label("Committee name", widget=form.Widget.HIDDEN)
    asf_uid: str = form.label("ASF UID", widget=form.Widget.HIDDEN)


class RequestVoteModeForm(form.Form):
    variant: REQUEST_VOTE_MODE = form.value(REQUEST_VOTE_MODE)
    committee_key: str = form.label("Committee name", widget=form.Widget.HIDDEN)
    current: sql.ApprovalAction = form.label("Current voting", widget=form.Widget.HIDDEN)
    target: sql.ApprovalAction = form.label("Change", widget=form.Widget.RADIO, required=True)
    explanation: str = form.label(
        "Reason",
        "Optional. Shown to the PMC in the CAP vote description.",
        default="",
        widget=form.Widget.TEXTAREA,
        max_length=constants.CAP_EXPLANATION_MAX_LENGTH,
        rows=3,
    )


class SetGithubUploadsForm(form.Form):
    variant: SET_GITHUB_UPLOADS = form.value(SET_GITHUB_UPLOADS)
    committee_key: str = form.label("Committee name", widget=form.Widget.HIDDEN)
    enabled: form.Bool = form.label(
        "Allow uploads from GitHub Actions",
        "Workflows in your projects' repositories can upload files to drafts, "
        "when a PMC member or release manager starts them.",
        widget=form.Widget.CHECKBOX,
        default=False,
    )


type CommitteesForm = Annotated[
    AddReleaseManagerForm
    | DisownUncataloguedForm
    | FileUncataloguedForm
    | RemoveReleaseManagerForm
    | RequestVoteModeForm
    | SetGithubUploadsForm,
    form.DISCRIMINATOR,
]
