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

"""Questions for a model at llm.apache.org, which ATR asks to help with some checks.

A check which asks one has to cope with getting no answer, as the service can be busy or away.
"""

import asyncio
import json
import re
from typing import Any, Final

import aiohttp

import atr.config as config
import atr.log as log
import atr.util as util

_ATTEMPTS: Final[int] = 3
_JSON_OBJECT: Final[re.Pattern[str]] = re.compile(r"\{.*\}", re.DOTALL)
_TIMEOUT: Final[aiohttp.ClientTimeout] = aiohttp.ClientTimeout(total=60, connect=10)


async def ask(instructions: str, question: str, max_tokens: int = 300) -> dict[str, Any] | None:
    """Ask the model a question which it answers with a JSON object, or None if it gives no such answer."""
    conf = config.get()
    if not conf.LLM_API_TOKEN:
        return None
    body = {
        "model": conf.LLM_MODEL,
        "temperature": 0,
        "max_tokens": max_tokens,
        # A model which reasons before it answers takes several times as long, for the same answers
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": question}],
    }
    headers = {"Authorization": f"Bearer {conf.LLM_API_TOKEN}"}
    url = f"{conf.LLM_API_URL.rstrip('/')}/chat/completions"
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            async with util.create_secure_session(timeout=_TIMEOUT) as session:
                async with session.post(url, json=body, headers=headers) as response:
                    status = response.status
                    reply = await response.json() if (status == 200) else None
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            log.warning(f"No answer from the model on attempt {attempt}: {type(e).__name__}")
            status, reply = None, None
        if reply is not None:
            return _answer(reply)
        # The service says 429 when we're over our rate limit, which clears within a minute
        if (status is not None) and (status != 429) and (status < 500):
            log.warning(f"The model service returned HTTP {status}")
            return None
        if attempt < _ATTEMPTS:
            await asyncio.sleep(5 * attempt)
    return None


def model() -> str | None:
    """The model that questions go to, or None if ATR has no token for the service."""
    conf = config.get()
    return conf.LLM_MODEL if conf.LLM_API_TOKEN else None


def _answer(reply: Any) -> dict[str, Any] | None:
    try:
        content = reply["choices"][0]["message"]["content"]
        found = _JSON_OBJECT.search(content)
        answer = json.loads(found.group()) if found else None
    except KeyError, IndexError, TypeError, ValueError:
        return None
    return answer if isinstance(answer, dict) else None
