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

import base64
import hashlib

import pytest

import atr.models.distribution as models_distribution
import atr.models.safe as safe
import atr.models.sql as sql
import atr.shared.distribution as distribution

_SHA1 = hashlib.sha1(b"archive", usedforsecurity=False).hexdigest()
_SHA256 = hashlib.sha256(b"archive").hexdigest()
_SHA512 = hashlib.sha512(b"archive").hexdigest()
_INTEGRITY = "sha512-" + base64.b64encode(hashlib.sha512(b"archive").digest()).decode()
_VERSION = safe.VersionKey("1.0.0")


@pytest.mark.parametrize("value", [f"sha1:{_SHA1}", f"sha256:{_SHA256}", f"sha512:{_SHA512}"])
def test_checksum_accepts_algorithm_and_digest(value: str) -> None:
    assert str(safe.Checksum(value)) == value


@pytest.mark.parametrize(
    "value",
    [_SHA256, f"md5:{_SHA256[:32]}", f"sha256-{_SHA256}", f"sha256:{_SHA256[:-1]}", f"sha256:{_SHA512}", "sha256:"],
    ids=["no-algorithm", "unknown-algorithm", "no-colon", "too-short", "too-long", "no-digest"],
)
def test_checksum_refuses_other_forms(value: str) -> None:
    with pytest.raises(ValueError):
        safe.Checksum(value)


@pytest.mark.parametrize("digest", [_SHA256, f"sha256:{_SHA256}"], ids=["bare", "prefixed"])
def test_checksums_artifact_hub(digest: str) -> None:
    found = distribution.distribution_checksums(sql.DistributionPlatform.ARTIFACT_HUB, {"digest": digest}, _VERSION)
    assert found == {f"sha256:{_SHA256}"}


def test_checksums_docker_hub_include_each_architecture() -> None:
    data = {"digest": f"sha256:{_SHA256}", "images": [{"digest": f"sha256:{_SHA256[::-1]}"}, {"digest": None}]}
    found = distribution.distribution_checksums(sql.DistributionPlatform.DOCKER_HUB, data, _VERSION)
    assert found == {f"sha256:{_SHA256}", f"sha256:{_SHA256[::-1]}"}


@pytest.mark.parametrize("platform", [sql.DistributionPlatform.MAVEN, sql.DistributionPlatform.PYPI])
def test_checksums_not_read_for_maven_or_pypi(platform: sql.DistributionPlatform) -> None:
    assert distribution.distribution_checksums(platform, {"digest": _SHA256}, _VERSION) == set()


@pytest.mark.parametrize("key", ["1.0.0", "v1.0.0"])
def test_checksums_npm_read_integrity_and_shasum(key: str) -> None:
    data = {"versions": {key: {"dist": {"integrity": _INTEGRITY, "shasum": _SHA1}}, "0.9.0": {"dist": {}}}}
    found = distribution.distribution_checksums(sql.DistributionPlatform.NPM, data, _VERSION)
    assert found == {f"sha512:{_SHA512}", f"sha1:{_SHA1}"}


def test_checksums_npm_without_the_version() -> None:
    data = {"versions": {"0.9.0": {"dist": {"shasum": _SHA1}}}}
    assert distribution.distribution_checksums(sql.DistributionPlatform.NPM_SCOPED, data, _VERSION) == set()


def test_data_folds_case_and_takes_blank_as_absent() -> None:
    fields = {"platform": sql.DistributionPlatform.NPM, "package": "example", "version": "1.0.0", "details": False}
    upper = models_distribution.Data.model_validate({**fields, "checksum": f" SHA256:{_SHA256.upper()} "})
    blank = models_distribution.Data.model_validate({**fields, "checksum": ""})
    assert (str(upper.checksum), blank.checksum) == (f"sha256:{_SHA256}", None)


def test_platform_fields_say_where_a_checksum_is_compared() -> None:
    compared = {name for name, fields in distribution.platform_fields().items() if fields["checksum"]}
    assert compared == {"Artifact Hub", "Docker Hub", "npm", "npm (scoped)"}


@pytest.mark.parametrize("platform", list(sql.DistributionPlatform))
def test_platforms_name_only_known_algorithms(platform: sql.DistributionPlatform) -> None:
    for algorithm in platform.value.checksum_algorithms:
        assert str(safe.Checksum(f"{algorithm}:{'0' * len(hashlib.new(algorithm).hexdigest())}"))
