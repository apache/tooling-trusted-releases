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

import asyncio
import logging
import pathlib
import sys

import structlog
from cyclonedx.model.bom import Bom
from cyclonedx.output import make_outputter
from cyclonedx.schema import OutputFormat
from cyclonedx.schema.schema import SCHEMA_VERSIONS

import atr.log as log
import atr.loggers as loggers

from . import models, osv
from .conformance import ntia_2021_issues
from .cyclonedx import validate_cli, validate_py
from .licenses import check
from .sbomqs import total_score
from .tool import plugin_outdated_version
from .utilities import (
    bundle_to_ntia_patch,
    bundle_to_vuln_patch,
    json_dumps_strict,
    patch_document,
    patch_to_data,
    path_to_bundle,
)


def command_license(bundle: models.bundle.Bundle) -> None:
    _, warnings, errors = check(bundle.bom)
    if warnings:
        print("WARNINGS (Category B):")
        for warning in warnings:
            version_str = f" {warning.component_version}" if warning.component_version else ""
            scope_str = f" [scope: {warning.scope}]" if warning.scope else ""
            print(f"  - {warning.component_name}{version_str}: {warning.license_expression}{scope_str}")
        print()
    if errors:
        print("ERRORS (Category X):")
        for error in errors:
            version_str = f" {error.component_version}" if error.component_version else ""
            scope_str = f" [scope: {error.scope}]" if error.scope else ""
            unknown_suffix = " (Category X due to unknown license identifiers)" if error.any_unknown else ""
            name_str = f"{error.component_name}{version_str}"
            license_str = f"{error.license_expression}{scope_str}{unknown_suffix}"
            print(f"  - {name_str}: {license_str}")
        print()
    if (not warnings) and (not errors):
        print("All licenses are approved (Category A)")


def command_merge(bundle: models.bundle.Bundle) -> None:
    # TODO: This bypasses apply_patch, so it doesn't record the ATR tool or bump the version
    patch_ops = asyncio.run(bundle_to_ntia_patch(bundle))
    if patch_ops:
        output = patch_document(bundle.doc, patch_ops)
    else:
        output = bundle.doc
    if bundle.source_type == "json":
        print(json_dumps_strict(output))
    else:
        bom: Bom | None = Bom.from_json(data=output)
        if bom is None:
            log.error("Could not generate patched Bom")
            return
        print(make_outputter(bom, OutputFormat.XML, bundle.spec_version).output_as_string(indent=2))


def command_missing(bundle: models.bundle.Bundle) -> None:
    _warnings, errors = ntia_2021_issues(bundle)
    for error in errors:
        print(error)


def command_osv(bundle: models.bundle.Bundle) -> None:
    results, ignored = asyncio.run(osv.scan_bundle(bundle))
    ignored_count = len(ignored)
    if ignored_count > 0:
        log.warning("Components ignored (missing purl or version)", count=ignored_count)
    for component_result in results:
        print(component_result.ref)
        for vuln in component_result.vulnerabilities:
            vuln_id = vuln.id
            modified = vuln.modified
            summary = vuln.summary
            print(f"  {vuln_id} {modified} {summary}")


def command_outdated(bundle: models.bundle.Bundle) -> None:
    outdated = plugin_outdated_version(bundle.bom)
    if outdated:
        print(outdated)
    else:
        print("no outdated tool found")


def command_patch_ntia(bundle: models.bundle.Bundle) -> None:
    patch_ops = asyncio.run(bundle_to_ntia_patch(bundle))
    if patch_ops:
        patch_data = patch_to_data(patch_ops)
        print(json_dumps_strict(patch_data))
    else:
        print("no patch needed")


def command_patch_vuln(bundle: models.bundle.Bundle) -> None:
    results, _ = asyncio.run(osv.scan_bundle(bundle))
    patch_ops = asyncio.run(bundle_to_vuln_patch(bundle, results))
    if patch_ops:
        patch_data = patch_to_data(patch_ops)
        print(json_dumps_strict(patch_data))
    else:
        print("no patch needed")


def command_scores(bundle: models.bundle.Bundle) -> None:
    patch_ops = asyncio.run(bundle_to_ntia_patch(bundle))
    if patch_ops:
        merged = patch_document(bundle.doc, patch_ops)
        print(total_score(bundle.doc), "->", total_score(merged))
    else:
        print(total_score(bundle.doc))


def command_validate_cli(bundle: models.bundle.Bundle) -> None:
    errors = validate_cli(bundle)
    if not errors:
        print("valid")
    else:
        for i, e in enumerate(errors):
            print(e)
            if i > 25:
                print("...")
                break


def command_validate_py(bundle: models.bundle.Bundle) -> None:
    errors = validate_py(bundle)
    if not errors:
        print("valid")
    else:
        for i, e in enumerate(errors):
            print(e)
            if i > 10:
                print("...")
                break


def command_where(bundle: models.bundle.Bundle) -> None:
    _warnings, errors = ntia_2021_issues(bundle)
    for error in errors:
        match error:
            case models.conformance.MissingProperty():
                print(f"metadata.{error.property.name}")
                print()
            case models.conformance.MissingComponentProperty():
                components = bundle.doc.get("components", [])
                primary_component = bundle.bom.metadata.component if bundle.bom.metadata else None
                if (error.index is not None) and len(components) > 0:
                    print(json_dumps_strict(components[error.index]))
                    print()
                elif primary_component is not None:
                    print(primary_component.as_json(SCHEMA_VERSIONS[bundle.spec_version]))
                    print()


def main() -> None:  # noqa: C901
    if len(sys.argv) < 3:
        print("Usage: python -m atr.sbom <COMMAND> <SBOM PATH>")
        print(
            "COMMAND can be one of: license, merge, missing, osv, "
            "outdated, patch-ntia, patch-vuln, scores, validate-cli, validate-py, where"
        )
        sys.exit(1)
    setup_cli_logging()
    path = pathlib.Path(sys.argv[2])
    try:
        bundle = path_to_bundle(path)
    except Exception:
        # path_to_bundle raises on a missing or malformed file - route that
        # through logging rather than dumping a raw traceback at the user
        log.exception("Could not load bundle", path=str(path))
        sys.exit(1)
    match sys.argv[1]:
        case "license":
            command_license(bundle)
        case "merge":
            command_merge(bundle)
        case "missing":
            command_missing(bundle)
        case "osv":
            command_osv(bundle)
        case "outdated":
            command_outdated(bundle)
        case "patch-ntia":
            command_patch_ntia(bundle)
        case "patch-vuln":
            command_patch_vuln(bundle)
        case "scores":
            command_scores(bundle)
        case "validate-cli":
            command_validate_cli(bundle)
        case "validate-py":
            command_validate_py(bundle)
        case "where":
            command_where(bundle)
        case _:
            log.error("Unknown command", command=sys.argv[1])
            sys.exit(1)


def setup_cli_logging(level: int = logging.INFO) -> None:
    """Wire up console logging for a standalone CLI run.

    Under the ATR server these SBOM functions already get structlog configured
    at startup, so any log.* calls route to the usual log files. This does the
    equivalent for a bare `python -m atr.sbom` invocation - the same log.* calls,
    only rendered to stderr - so diagnostics behave sensibly whichever way in we
    came.
    """
    shared = loggers.shared_processors()
    loggers.configure_structlog(shared)

    # Diagnostics go to stderr so command output on stdout stays pipeable
    handler = logging.StreamHandler(sys.stderr)
    renderer: structlog.types.Processor = structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    handler.setFormatter(loggers.create_output_formatter(shared, renderer))
    logging.basicConfig(level=level, handlers=[handler], force=True)
