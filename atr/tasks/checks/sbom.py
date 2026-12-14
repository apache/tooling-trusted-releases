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
import dataclasses
import datetime
from typing import Any, Final

import aiofiles.os
import aiohttp

import atr.analysis as analysis
import atr.log as log
import atr.models.results as results
import atr.sbom.licenses as licenses
import atr.sbom.maintenance as maintenance
import atr.sbom.models.licenses
import atr.sbom.observations as observations
import atr.sbom.streaming as streaming
import atr.tasks.checks as checks
import atr.tasks.task as task

# Release policy fields which this check relies on - used for result caching
INPUT_POLICY_KEYS: Final[list[str]] = []
INPUT_EXTRA_ARGS: Final[list[str]] = ["suffixed_file_existence"]
CHECK_VERSION: Final[str] = "3"
REVIEW_VERSION: Final = "6"
RISK_THRESHOLD: Final = 0.6
_DEADLINE_SECONDS: Final = 540


async def check(args: checks.FunctionArguments) -> results.Results | None:
    """Check an SBOM exists for an artifact."""
    recorder = await args.recorder(CHECK_VERSION)
    if not (primary_abs_path := await recorder.abs_path()):
        return None
    if args.primary_rel_path is None:
        return None

    log.info(f"Checking SBOM exists for {primary_abs_path}")

    try:
        result_data = await _check_core_logic(recorder, str(args.primary_rel_path))
    except OSError as e:
        raise task.CheckRetryableError("Error during SBOM check execution", {"error": str(e)}) from e

    match result_data:
        case {"error": error} if error:
            await recorder.suggestion(error, result_data)
        case _ if result_data.get("found"):
            await recorder.note("SBOM located successfully", result_data)
        case _:
            raise RuntimeError("SBOM location failed for unknown reasons")

    return None


async def review(args: checks.FunctionArguments) -> results.Results | None:
    recorder = await args.recorder(REVIEW_VERSION)
    if (path := await recorder.abs_path()) is None:
        return None
    try:
        inventory, _ = await asyncio.to_thread(streaming.sbom, path.path)
    except streaming.MalformedError as error:
        await recorder.concern(f"SBOM structure cannot be interpreted reliably: {error}", {"problem": str(error)})
        return None
    except streaming.UnsupportedError:
        return None
    except (OSError, streaming.LimitError) as error:
        raise task.CheckRetryableError("SBOM structure could not be checked", {"error": str(error)}) from error
    await _licenses(recorder, inventory)
    if recorder.embargoed:
        return None
    try:
        async with asyncio.timeout(_DEADLINE_SECONDS):
            await _risks(recorder, inventory)
    except (
        TimeoutError,
        OSError,
        aiohttp.ClientError,
        ValueError,
        streaming.MalformedError,
        streaming.LimitError,
    ) as error:
        raise task.CheckRetryableError("SBOM maintenance lookup did not complete", {"error": str(error)}) from error
    return None


async def _check_core_logic(recorder: checks.Recorder, artifact_rel_path: str) -> dict[str, Any]:
    """Verify an SBOM exists for the specified artifact."""

    # The candidates are relative to the release root, so resolving each through the recorder keeps
    # the parent-directory search bounded to the revision rather than climbing the filesystem
    sbom_expected_paths = analysis.sbom_candidates(artifact_rel_path, analysis.SBOM_SUFFIXES)
    log.info(f"Attempting to find one of: '{','.join(sbom_expected_paths)}'")

    return await _check_core_logic_find_sboms(recorder, sbom_expected_paths)


async def _check_core_logic_find_sboms(recorder: checks.Recorder, sbom_expected_paths: list[str]) -> dict[str, Any]:

    for sbom in sbom_expected_paths:
        abs_path = await recorder.abs_path(sbom)
        if (abs_path is not None) and await aiofiles.os.path.exists(abs_path.path):
            return {
                "found": True,
                "sbom_path": sbom,
                "status": "SBOM present",
            }

    return {
        "found": False,
        "error": "Could not locate a matching SBOM",
        "error_kind": "missing_sbom",
    }


def _headline(names: list[str]) -> str:
    return f"Packages {_listed(names)}"


def _license_name(component: streaming.LicensedComponent) -> str:
    key = maintenance.package_key(component.purl) if component.purl else None
    name = (key or component.name).removeprefix("pkg:")
    return f"{name}@{component.version}" if component.version else name


async def _licenses(recorder: checks.Recorder, inventory: streaming.Inventory) -> None:
    # One result for each scope. An optional component can still ship with the release, so it's
    # as much a concern as a required one, but an excluded one never does
    flagged: dict[str, list[str]] = {}
    unknown: set[str] = set()
    for component in inventory.licensed_components:
        choices = [licenses.assess(expression, explicit) for expression, explicit in component.licenses]
        rejected = [choice for choice in choices if (choice.category == atr.sbom.models.licenses.Category.X)]
        if not rejected:
            continue
        flagged.setdefault(component.scope, []).append(_license_name(component))
        if any(choice.any_unknown for choice in rejected):
            unknown.add(component.scope)
    for scope in ("required", "optional", "excluded"):
        names = sorted(flagged.get(scope, []))
        if not names:
            continue
        suffix = " (including unrecognised licences)" if (scope in unknown) else ""
        data = {
            # The SBOM report reads the "licenses" finding as the required components alone
            "finding": "licenses" if (scope == "required") else f"licenses-{scope}",
            "scope": scope,
            "licensed_components": len(inventory.licensed_components),
            "license_count": len(names),
        }
        headline = f"{_headline(names)} have" if (scope == "required") else _scoped_headline(scope, names)
        record = recorder.note if (scope == "excluded") else recorder.concern
        await record(f"{headline} Category X licences{suffix}", data)


def _listed(names: list[str]) -> str:
    remainder = f" (and {len(names) - 3} more)" if (len(names) > 3) else ""
    return f"{', '.join(names[:3])}{remainder}"


async def _risks(recorder: checks.Recorder, inventory: streaming.Inventory) -> None:
    sources: dict[str, list[str]] = {}
    for purl in inventory.purls:
        if key := maintenance.package_key(purl):
            sources.setdefault(key, []).append(purl)
    packages = await observations.collect(sorted(sources))
    now = datetime.datetime.now(datetime.UTC)
    flagged = []
    scored = 0
    for key, purls in sources.items():
        package = packages.get(key, {})
        score = maintenance.score(
            active_maintainers=package.get("active_maintainers"),
            archived=package.get("archived"),
            dds=package.get("dds"),
            governance_files=package.get("governance_files"),
            latest_release_at=package.get("latest_release_at"),
            rankings_average=package.get("rankings_average"),
            now=now,
        )
        if score.risk is None:
            continue
        scored += 1
        if score.risk > RISK_THRESHOLD:
            flagged.append({"key": key, "source_purls": purls, **package, **dataclasses.asdict(score)})
    if not flagged:
        return
    flagged.sort(key=lambda row: (-row["risk"], row["key"]))
    names = [row["key"].removeprefix("pkg:") for row in flagged]
    await recorder.concern(
        f"{_headline(names)} have maintenance risk above {RISK_THRESHOLD:g}",
        {
            "finding": "risk",
            "generated_at": now.isoformat(),
            "threshold": RISK_THRESHOLD,
            "packages": len(sources),
            "scored": scored,
            "unknown": len(sources) - scored,
            "risk_count": len(flagged),
            "risks": flagged,
            "risks_truncated": False,
            "attribution": "ecosyste.ms (CC BY-SA 4.0) with inferred Apache Gitbox mirrors; no deps.dev source veto",
        },
    )


def _scoped_headline(scope: str, names: list[str]) -> str:
    # "Optional component a declares" or "Excluded components a, b, c (and 2 more) declare"
    if len(names) == 1:
        return f"{scope.capitalize()} component {names[0]} declares"
    return f"{scope.capitalize()} components {_listed(names)} declare"
