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

import atr.config as config
import atr.llm as llm


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('{"mentioned": "yes", "quote": "a"}', {"mentioned": "yes", "quote": "a"}),
        # Some models put the object in a code block, or say something before it
        ('```json\n{"mentioned": "no"}\n```', {"mentioned": "no"}),
        ("I can't say", None),
        ('{"mentioned": ', None),
        ('["yes"]', None),
        (None, None),
    ],
)
def test_answer_is_the_json_object_in_the_reply(content: str | None, expected: dict[str, str] | None) -> None:
    assert llm._answer({"choices": [{"message": {"content": content}}]}) == expected


@pytest.mark.parametrize("reply", [{}, {"choices": []}, {"choices": [{}]}, "text", None])
def test_answer_is_none_for_a_reply_of_another_shape(reply: object) -> None:
    assert llm._answer(reply) is None


@pytest.mark.asyncio
async def test_no_question_is_asked_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.get(), "LLM_API_TOKEN", None, raising=False)

    def no_session(*_args: object, **_kwargs: object) -> None:
        pytest.fail("A request was made without a token")

    monkeypatch.setattr(llm.util, "create_secure_session", no_session)
    assert llm.model() is None
    assert await llm.ask("instructions", "question") is None


def test_model_is_the_configured_one_when_there_is_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.get(), "LLM_API_TOKEN", "token", raising=False)
    monkeypatch.setattr(config.get(), "LLM_MODEL", "test-model", raising=False)
    assert llm.model() == "test-model"
