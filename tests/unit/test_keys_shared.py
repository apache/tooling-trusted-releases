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

import atr.models.sql as sql
import atr.shared.keys as keys
import atr.storage.datatypes as datatypes
import atr.storage.outcome as outcome


def test_publication_notices_report_disabled_and_failed_committees() -> None:
    publications = {
        "delta": outcome.Result(datatypes.KeysPublish.AUTOMATION_DISABLED),
        "alpha": outcome.Result(datatypes.KeysPublish.AUTOMATION_DISABLED),
        "beta": outcome.Result(datatypes.KeysPublish.PUBLISHED),
        "gamma": outcome.Result(datatypes.KeysPublish.SVN_NOT_CONFIGURED),
        "epsilon": outcome.Error(RuntimeError("publish failed")),
    }

    notice = keys.publication_added_notice(publications)
    warning = keys.publication_removed_warning(publications)
    failure = keys.publication_failed_warning(publications)

    assert keys.publication_disabled(publications) == ["alpha", "delta"]
    assert (notice is not None) and ("alpha and delta" in notice)
    assert (warning is not None) and ("alpha and delta" in warning)
    assert (failure is not None) and ("epsilon (publish failed)" in failure)
    assert keys.publication_added_notice({"beta": outcome.Result(datatypes.KeysPublish.PUBLISHED)}) is None
    assert keys.publication_removed_warning({}) is None
    assert keys.publication_failed_warning({"beta": outcome.Result(datatypes.KeysPublish.PUBLISHED)}) is None


def test_signing_keys_list_shows_only_expiry_dates_and_problems() -> None:
    live = _signing_key("0123456789abcdef0123456789abcdef01234567", None)
    expired = _signing_key(
        "89abcdef0123456789abcdef0123456789abcdef", datetime.datetime(2020, 12, 31, tzinfo=datetime.UTC)
    )

    rendered = str(keys.signing_keys_list([live, expired]))

    assert ">Good<" not in rendered
    assert rendered.count("expires") == 1
    assert ">Expired<" in rendered


def _signing_key(fingerprint: str, expires: datetime.datetime | None) -> sql.SigningKey:
    return sql.SigningKey(
        fingerprint=fingerprint,
        certificate_fingerprint="0123456789abcdef0123456789abcdef01234567",
        key_id=fingerprint[-16:],
        algorithm=1,
        length=4096,
        created=datetime.datetime(2016, 1, 1, tzinfo=datetime.UTC),
        expires=expires,
    )
