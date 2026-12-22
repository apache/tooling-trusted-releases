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

from __future__ import annotations

import copy
import json
import re
import urllib.parse
from typing import TYPE_CHECKING, Any, Literal

import aiohttp
import cvss
from cyclonedx.model.bom import Bom
from cyclonedx.output import BaseOutput, make_outputter
from cyclonedx.schema import OutputFormat, SchemaVersion
from defusedxml import ElementTree

if TYPE_CHECKING:
    import pathlib

    from cyclonedx.model import Property

    import atr.sbom.models.osv as osv

import jsonpatch
import jsonpointer

import atr.log as log
import atr.util as util

from . import constants, models

if True:

    def get_atr_version():
        try:
            from atr import metadata

            return metadata.version
        except ImportError:
            return "cli"


_ATR_VERSION = get_atr_version()
_FETCH_MAX_SIZE = 64 * 1024 * 1024
_SCORING_METHODS_OSV = {"CVSS_V2": "CVSSv2", "CVSS_V3": "CVSSv3", "CVSS_V4": "CVSSv4"}
_SCORING_METHODS_CDX = {"CVSSv2": "CVSS_V2", "CVSSv3": "CVSS_V3", "CVSSv4": "CVSS_V4", "other": "Other"}
_CDX_SEVERITIES = ["critical", "high", "medium", "low", "info", "none", "unknown"]
_TOOL_METADATA = {
    "bom-ref": "tool:asf:atr",
    "provider": constants.conformance.ASF_ENTITY,
    "name": "Apache Trusted Releases",
    "authenticated": True,
    "version": _ATR_VERSION,
}


def apply_patch(
    reason: str, revision: str, bundle: models.bundle.Bundle, patch_ops: models.patch.Patch
) -> tuple[int, dict[str, Any]]:
    """Take a list of patch operations and apply them to the bundle. Returns the patched document, with the
    task recorded in `properties` and the SBOM version number incremented as per the CDX spec.

    With nothing to apply we leave the bundle alone - no task record, no tool, and no version bump."""
    if not patch_ops:
        return bundle.bom.version, bundle.doc
    _record_task(reason, revision, bundle.doc, patch_ops)
    new_version = _increment_version(bundle.doc, patch_ops)
    return new_version, patch_document(bundle.doc, patch_ops)


def bundle_outputter(bundle_value: models.bundle.Bundle) -> BaseOutput:
    return make_outputter(
        bom=bundle_value.bom, output_format=OutputFormat.JSON, schema_version=bundle_value.spec_version
    )


async def bundle_to_ntia_patch(bundle_value: models.bundle.Bundle) -> models.patch.Patch:
    from .conformance import ntia_2021_issues, ntia_2021_patch

    _warnings, errors = ntia_2021_issues(bundle_value)
    async with util.create_secure_session(timeout=aiohttp.ClientTimeout(total=30, connect=10)) as session:
        patch_ops = await ntia_2021_patch(session, bundle_value.doc, errors)
    return patch_ops


async def bundle_to_vuln_patch(
    bundle_value: models.bundle.Bundle, vulnerabilities: list[osv.ComponentVulnerabilities]
) -> models.patch.Patch:
    from .osv import vuln_patch

    patch_ops = await vuln_patch(bundle_value.doc, vulnerabilities)
    return patch_ops


def cdx_severity_to_osv(severity: list[dict[str, str | float]]) -> tuple[str | None, list[dict[str, str]]]:
    severities = [
        {
            "score": str(s.get("score", str(s.get("vector", "")))),
            "type": _SCORING_METHODS_CDX.get(str(s.get("method", "other"))),
        }
        for s in severity
    ]
    textual = severity[0].get("severity")
    return str(textual), severities


def ensure_metadata(doc: dict[str, Any], patch_ops: models.patch.Patch) -> None:
    if get_pointer(doc, "/metadata") is not None:
        return
    # Patches are built against the original doc, so don't queue a second bootstrap that would clobber the first
    if any((op.op == "add") and (op.path == "/metadata") for op in patch_ops):
        return
    patch_ops.append(models.patch.AddOp(op="add", path="/metadata", value={}))


async def fetch(url: str) -> bytes | None:
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https") or (parsed.hostname not in {"downloads.apache.org", "archive.apache.org"}):
        raise ValueError("SBOM URL must use downloads.apache.org or archive.apache.org over HTTPS")
    if parsed.username or parsed.password or (parsed.port not in (None, 443)):
        raise ValueError("SBOM URL must not contain credentials or a nonstandard port")
    async with util.create_secure_session(timeout=aiohttp.ClientTimeout(total=60), public=True) as session:
        async with session.get(url, allow_redirects=False) as response:
            response.raise_for_status()
            if response.status != 200:
                log.warning(f"The SBOM at {url} returned status {response.status}")
                return None
            if (response.content_length is not None) and (response.content_length > _FETCH_MAX_SIZE):
                log.warning(f"The SBOM at {url} is too large ({response.content_length} bytes)")
                return None
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.content.iter_chunked(65536):
                size += len(chunk)
                if size > _FETCH_MAX_SIZE:
                    log.warning(f"The SBOM at {url} is too large (limit {_FETCH_MAX_SIZE})")
                    return None
                chunks.append(chunk)
            return b"".join(chunks)


def get_pointer(doc: dict[str, Any], path: str) -> Any | None:
    try:
        return resolve_pointer(doc, path)
    except ValueError as exc:
        # TODO: This is not necessarily stable
        if str(exc) == "JSON pointer cannot be resolved":
            return None
        raise


def get_props_from_bundle(bundle_value: models.bundle.Bundle) -> tuple[int, list[Property]]:
    version: int = bundle_value.bom.version
    properties = bundle_value.bom.properties
    return version, [p for p in properties if "asf:atr:" in p.name]


def json_dumps_strict(value: Any) -> str:
    return json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def json_loads_strict(text: str | bytes) -> Any:
    value = json.loads(text, object_pairs_hook=_json_object)
    json_dumps_strict(value).encode()
    return value


def osv_severity_to_cdx(severity: list[dict[str, Any]] | None, textual: str) -> list[dict[str, str | float]] | None:
    if severity is not None:
        return [
            {
                "severity": _map_severity(textual),
                "method": _SCORING_METHODS_OSV.get(s.get("type", ""), "other"),
                **_extract_cdx_score(_SCORING_METHODS_OSV.get(s.get("type", ""), "other"), s.get("score", "")),
            }
            for s in severity
        ]
    return None


def patch_document(doc: dict[str, Any], patch_ops: models.patch.Patch) -> dict[str, Any]:
    patched_doc = jsonpatch.apply_patch(doc, patch_to_data(patch_ops))
    if not isinstance(patched_doc, dict):
        raise ValueError("Patched SBOM document must be a JSON object")
    return patched_doc


def patch_to_data(patch_ops: models.patch.Patch) -> list[dict[str, Any]]:
    return [op.model_dump(by_alias=True, exclude_none=True) for op in patch_ops]


def path_to_bundle(path: pathlib.Path) -> models.bundle.Bundle:
    return text_to_bundle(path.read_text(encoding="utf-8"), path)


def record_atr_tool(doc: dict[str, Any], patch_ops: models.patch.Patch) -> models.patch.Patch:
    """Ensure the ATR tool is recorded under metadata.tools.services, refreshing it if already present."""
    ensure_metadata(doc, patch_ops)
    tools: dict[str, Any] | None = get_pointer(doc, "/metadata/tools")
    services: list[dict[str, Any]] | None = get_pointer(doc, "/metadata/tools/services")
    if tools is None:
        patch_ops.append(models.patch.AddOp(op="add", path="/metadata/tools", value={}))
    if services is None:
        services = []
        patch_ops.append(models.patch.AddOp(op="add", path="/metadata/tools/services", value=services))
    try:
        tool_index = [s.get("bom-ref", "") for s in services].index("tool:asf:atr")
    except ValueError:
        tool_index = -1
    if tool_index == -1:
        patch_ops.append(
            models.patch.AddOp(op="add", path=f"/metadata/tools/services/{len(services)}", value=_TOOL_METADATA)
        )
    else:
        # If we ever add more metadata to this, such as task-specific properties under the tool, this changes
        patch_ops.append(
            models.patch.ReplaceOp(op="replace", path=f"/metadata/tools/services/{tool_index}", value=_TOOL_METADATA)
        )
    return patch_ops


def record_manufacturer(doc: dict[str, Any], patch_ops: models.patch.Patch) -> models.patch.Patch:
    """Record ASF as the BOM manufacturer - the organisation that produced it."""
    # Generation-only - we deliberately don't stamp this in the ntia_2021_patch conformance flow
    ensure_metadata(doc, patch_ops)
    patch_ops.append(
        models.patch.AddOp(op="add", path="/metadata/manufacturer", value=constants.conformance.ASF_ENTITY)
    )
    return patch_ops


def resolve_pointer(doc: dict[str, Any], path: str) -> Any:
    try:
        value = jsonpointer.resolve_pointer(doc, path)
    except jsonpointer.JsonPointerException:
        raise ValueError("JSON pointer cannot be resolved") from None
    return copy.deepcopy(value)


def text_to_bundle(text: str, path: pathlib.Path) -> models.bundle.Bundle:
    bom: Bom | None = None
    source_type: Literal["json", "xml"] | None = None
    # Default to latest schema version
    spec_version: SchemaVersion | None = None
    if path.name.endswith(".json"):
        bom_json: dict[str, Any] = json.loads(text)
        bom = Bom.from_json(data=bom_json)
        source_type = "json"
        version_str = bom_json.get("specVersion", "1.7")
        spec_version = SchemaVersion.from_version(version_str)
    elif path.name.endswith(".xml"):
        bom_xml = ElementTree.fromstring(text)
        bom = Bom.from_xml(bom_xml)
        tag = re.match(r"\{http://cyclonedx.org/schema/bom/(.+)}", bom_xml.tag)
        version = "1.7"
        if tag:
            version = tag.group(1)
        spec_version = SchemaVersion.from_version(version)
        source_type = "xml"
        if bom:
            outputter: BaseOutput = make_outputter(
                bom=bom, output_format=OutputFormat.JSON, schema_version=spec_version
            )
            text = outputter.output_as_string()
    if not bom or not source_type or not spec_version:
        raise ValueError("Error importing BOM")
    return models.bundle.Bundle(
        doc=json_loads_strict(text),
        bom=bom,
        path=path,
        text=text,
        source_type=source_type,
        spec_version=spec_version,
    )


def _extract_cdx_score(type: str, score_str: str) -> dict[str, str | float]:
    if ("CVSS" in score_str) or ("CVSS" in type):
        components = re.match(r"CVSS:(?P<version>\d+\.?\d*)/.+", score_str)
        parsed = None
        vector = score_str
        if components is None:
            # CVSS2 doesn't include the version in the string, but we know this is a CVSS vector
            parsed = cvss.CVSS2(vector)
        else:
            version = components.group("version")
            if ("3" in version) or ("V3" in type):
                parsed = cvss.CVSS3(vector)
            elif ("4" in version) or ("V4" in type):
                parsed = cvss.CVSS4(vector)
        if parsed is not None:
            # Pull a different score depending on which sections are filled out
            scores = parsed.scores()
            severities = parsed.severities()
            score: float | None = next((s for s in reversed(scores) if s is not None), None)
            severity = next((s for s in reversed(severities) if s is not None), "unknown")
            result: dict[str, str | float] = {"vector": vector, "severity": _map_severity(severity)}
            if score is not None:
                result["score"] = score
            return result
        # Some vector that failed to parse
        return {"vector": score_str}
    else:
        try:
            # Maybe the score is just a numeric score
            return {"score": float(score_str)}
        except ValueError:
            # If not, it must just be a string (eg. Ubuntu scoring system)
            return {"severity": score_str}


def _increment_version(doc: dict[str, Any], patch_ops: models.patch.Patch) -> int:
    version: int | None = get_pointer(doc, "/version")
    if version is not None:
        version = version + 1
        patch_ops.append(models.patch.ReplaceOp(op="replace", path="/version", value=version))
    else:
        # This shouldn't happen, but we can handle it just in case
        version = 1
        patch_ops.append(models.patch.AddOp(op="add", path="/version", value=version))
    return version


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        json_dumps_strict([item for key, item in pairs if item is not value[key]]).encode()
    return value


def _map_severity(severity: str) -> str:
    sev = severity.lower()
    if sev in _CDX_SEVERITIES:
        return sev
    else:
        # Map known github values
        if sev == "moderate":
            return "medium"
    return "unknown"


def _record_task(task: str, revision: str, doc: dict[str, Any], patch_ops: models.patch.Patch) -> models.patch.Patch:
    properties: list[dict[str, str]] | None = get_pointer(doc, "/properties")
    operation = {"name": f"asf:atr:{task}", "value": revision}
    if properties is None:
        patch_ops.append(models.patch.AddOp(op="add", path="/properties", value=[operation]))
    else:
        properties.append(operation)
        patch_ops.append(models.patch.ReplaceOp(op="replace", path="/properties", value=properties))
    return record_atr_tool(doc, patch_ops)
