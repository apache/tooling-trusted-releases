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
from typing import Final

import pydantic
import pytest
import quart
import quart_schema

import atr.blueprints.api
import atr.models.api as api
import atr.models.cle as cle
import atr.models.sql as sql

# The results with a field that isn't a plain string, number or literal
_RESULTS: Final[list[pydantic.BaseModel]] = [
    api.CatalogProjectResults(
        endpoint="/catalog/project",
        project="example",
        versions=[
            api.CatalogVersion(
                version="1.0.0",
                purl="pkg:software-id/apache.org/example@1.0.0",
                status="released",
                released=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                svn_revision=None,
                managed=False,
                cycle=None,
                checks=api.CatalogChecks(
                    notes=0,
                    suggestions=0,
                    concerns=0,
                    blockers=0,
                    exceptions=0,
                    checked=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC),
                ),
                distributions=[],
                artifacts=[],
            )
        ],
        cycles=[],
    ),
    api.DistributeSshRegisterResults(
        endpoint="/distribute/ssh/register", fingerprint="SHA256:abc", project="example", expires=1713547200
    ),
    api.PublisherJwtCreateResults(
        endpoint="/publisher/jwt/create", asfuid="user", project="example", jwt="token", expires=1713547200
    ),
    api.PublisherSshRegisterResults(
        endpoint="/publisher/ssh/register", fingerprint="SHA256:abc", project="example", expires=1713547200
    ),
    api.SshKeysListResults(
        endpoint="/ssh-keys/list",
        data=[sql.SSHKey(fingerprint="SHA256:abc", key="ssh-ed25519 AAAA", asf_uid="user")],
        count=1,
    ),
]


@pytest.fixture
def app():
    app = quart.Quart(__name__)
    quart_schema.QuartSchema(
        app, openapi_path="/api/openapi.json", openapi_provider_class=atr.blueprints.api.ApiOnlyOpenAPIProvider
    )
    atr.blueprints.api.register(app)
    return app


@pytest.fixture
async def document(app):
    response = await app.test_client().get("/api/openapi.json")
    return await response.get_json()


async def test_cle_routes_link_to_the_cle_schema(document):
    for path in ("/api/cle/project/{project_key}", "/api/cle/release/{project_key}/{version_key}"):
        schema = document["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema["externalDocs"]["url"] == cle.CLE_SCHEMA_URL


async def test_every_route_documents_its_response(document):
    undocumented = set()
    for path, operations in document["paths"].items():
        for operation in operations.values():
            described = [content for response in operation["responses"].values() for content in response["content"]]
            if not described:
                undocumented.add(path)
    assert undocumented == set()


async def test_test_routes_are_served_but_not_documented(app, document):
    served = {rule.rule for rule in app.url_map.iter_rules()}

    assert "/api/test/activate-project" in served
    assert "/api/test/archive-project" in served
    assert not any(path.startswith("/api/test/") for path in document["paths"])


@pytest.mark.parametrize("result", _RESULTS, ids=lambda result: type(result).__name__)
def test_result_is_accepted_when_read_back(result):
    """A declared response is dumped to JSON and then checked against its model."""
    dumped = result.model_dump(mode="json")

    assert pydantic.TypeAdapter(type(result)).validate_python(dumped) == result
