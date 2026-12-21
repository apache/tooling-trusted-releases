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

import pathlib
from types import SimpleNamespace

import pytest
import werkzeug.exceptions as exceptions

import atr.get.ref as ref
import atr.models.safe as safe


def test_validate_and_resolve_path_refuses_present_and_absent_state_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    root = tmp_path.resolve()
    (root / "state" / "embargoed" / "example" / "1.0.0").mkdir(parents=True)
    monkeypatch.setattr(ref.config, "get", lambda: SimpleNamespace(STATE_DIR=str(root / "state")))

    for version in ("1.0.0", "2.0.0"):
        with pytest.raises(exceptions.NotFound):
            ref._validate_and_resolve_path(safe.RelPath(f"state/embargoed/example/{version}"), root)
