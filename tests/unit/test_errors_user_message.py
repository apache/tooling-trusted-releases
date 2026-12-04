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

import pytest

import atr.errors as errors
import atr.storage as storage
import atr.storage.datatypes as datatypes
import atr.web as web


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(storage.AccessError("You are not a member of the PMC"), id="access-error"),
        pytest.param(web.FlashError("You are not a member of the PMC"), id="flash-error"),
        pytest.param(errors.ASFQuartException("You are not a member of the PMC", errorcode=403), id="4xx"),
        pytest.param(datatypes.RevisionMismatchError("You are not a member of the PMC"), id="revision-error"),
    ],
)
def test_a_message_written_for_users_is_shown(error: Exception):
    assert errors.user_message(error, "Error adding file") == "You are not a member of the PMC"


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError("[Errno 28] No space left on device: '/opt/atr/state/x'"), id="library"),
        pytest.param(errors.ASFQuartException("/opt/atr/state/x is missing", errorcode=500), id="5xx"),
    ],
)
def test_any_other_message_is_replaced(monkeypatch: pytest.MonkeyPatch, error: Exception):
    monkeypatch.setattr(errors.log, "get_request_id", lambda: "4647503c")

    text = errors.user_message(error, "Error adding file")

    assert text == "Error adding file. Request ID: 4647503c"


def test_no_request_id_is_shown_outside_a_request(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(errors.log, "get_request_id", lambda: None)

    assert errors.user_message(RuntimeError("boom"), "Error adding file") == "Error adding file."


def test_the_request_id_can_be_left_out(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(errors.log, "get_request_id", lambda: "4647503c")

    text = errors.user_message(RuntimeError("boom"), "Error adding file", with_request_id=False)

    assert text == "Error adding file."


def test_traceback_text_follows_the_cause_and_leaves_out_messages():
    try:
        try:
            raise OSError("/opt/atr/state/x is missing")
        except OSError as inner:
            raise RuntimeError("could not read /opt/atr/state/x") from inner
    except RuntimeError as outer:
        text = errors.traceback_text(outer)

    assert text.count("Traceback (most recent call last):") == 2
    assert "OSError\n" in text
    assert text.endswith("RuntimeError\n")
    assert "OSError: " not in text
    assert "RuntimeError: " not in text
