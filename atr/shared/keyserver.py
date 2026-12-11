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
from collections.abc import Sequence
from typing import Final

import htpy

import atr.db as db
import atr.htm as htm
import atr.models.results as results
import atr.models.sql as sql
import atr.util as util

_HOST: Final = "keyserver.ubuntu.com"
_STATES: Final[dict[str, tuple[str, str]]] = {
    "checking": ("bg-info", "Checking"),
    "uploading": ("bg-warning text-dark", "Uploading"),
    "visible": ("bg-success", "Visible"),
    "failed": ("bg-danger", "Failed"),
}


def render_tasks(tasks: Sequence[sql.Task]) -> htm.Element | None:
    if not tasks:
        return None
    started = next((task for task in tasks if _started(task)), None)
    waiting = any((task.status == sql.TaskStatus.QUEUED) and (task.result is None) for task in tasks)
    body: list[htm.Element] = []
    if started is None:
        body.append(htm.p(".mb-0")[f"ATR has queued an upload of this release's Maven signing keys to {_HOST}."])
    else:
        body.extend(_started_body(started))
    if waiting and (started is not None):
        body.append(htm.p(".mb-0.text-muted")["Another check of the keys is queued."])
    return htm.div("#keyserver-uploads.card.mb-4")[
        htm.div(".card-header")[htpy.h5(".mb-0")["Keyserver uploads"]],
        htm.div(".card-body")[*body],
    ]


async def setting_on(project_key: str) -> bool:
    async with db.session() as data:
        options = await data.project_security_options(project_key=project_key).get()
    return (options is not None) and options.keyserver_upload


async def status(release: sql.Release) -> tuple[htm.Element | None, bool]:
    if not await setting_on(release.project_key):
        return None, False
    tasks = await _tasks(release)
    pending = any(task.status in {sql.TaskStatus.QUEUED, sql.TaskStatus.ACTIVE} for task in tasks)
    return render_tasks(tasks), pending


def _key_row(key: results.KeyserverKey) -> htm.Element:
    badge_class, label = _STATES[key.state]
    since = util.format_datetime(datetime.datetime.fromisoformat(key.since))
    return htm.tr[
        htm.td[htm.code[key.fingerprint.upper()]],
        htm.td[htm.span(f".badge.{badge_class.replace(' ', '.')}")[label]],
        htm.td[since],
        htm.td[key.reason],
    ]


def _started(task: sql.Task) -> bool:
    return (task.status == sql.TaskStatus.ACTIVE) or (task.result is not None) or (task.error is not None)


def _started_body(task: sql.Task) -> list[htm.Element]:
    if task.error is not None:
        return [htm.p(".mb-0")[f"ATR's keyserver upload stopped with an error: {task.error}"]]
    outcome = task.result
    if not isinstance(outcome, results.KeyserverUpload):
        return [htm.p(".mb-0")[f"ATR is checking this release's Maven signing keys on {_HOST}."]]
    body: list[htm.Element] = []
    if outcome.keys:
        body.append(
            htm.table(".table.table-sm.table-bordered.mb-2")[
                htm.thead[htm.tr[htm.th["Key"], htm.th["Status"], htm.th["Since"], htm.th["Detail"]]],
                htm.tbody[*[_key_row(key) for key in outcome.keys]],
            ]
        )
    if outcome.message:
        body.append(htm.p(".mb-0")[outcome.message])
    if not body:
        body.append(htm.p(".mb-0")["None of the selected bundles was signed by a committee key."])
    return body


async def _tasks(release: sql.Release) -> list[sql.Task]:
    async with db.session() as data:
        query = data.task(
            project_key=release.project_key,
            version_key=release.version,
            task_type=sql.TaskType.KEYSERVER_UPLOAD,
        ).order_by(sql.sqlmodel.desc(sql.validate_instrumented_attribute(sql.Task.id)))
        return list(await query.all())
