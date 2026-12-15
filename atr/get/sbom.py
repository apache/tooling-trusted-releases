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

import asyncio
import json
from typing import Any, Literal

import atr.blueprints.get as get
import atr.db as db
import atr.db.interaction as interaction
import atr.get.compose as compose
import atr.get.report as report
import atr.get.vote as vote
import atr.htm as htm
import atr.log as log
import atr.models.results as results
import atr.models.safe as safe
import atr.models.sql as sql
import atr.paths as paths
import atr.render as render
import atr.sbom as sbom
import atr.shared as shared
import atr.template as template
import atr.util as util
import atr.web as web


@get.typed
async def quality(
    session: web.Committer,
    _sbom_quality: Literal["sbom/quality"],
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
    file_path: safe.RelPath,
) -> str:
    """
    URL: /sbom/quality/<project_key>/<version_key>/<file_path>
    """
    release = await shared.sbom.release_in_phase(session, project_key, version_key, with_committee=True)
    base_path = paths.release_directory(release)

    block = htm.Block()
    _phase_nav(block, release)
    block.h1["SBOM report"]
    block.p["A report on the SBOM ", htm.code[str(file_path)], "."]

    task = await _score_task(str(file_path), project_key, release, version_key)
    task_result = _score_result(task)
    review_task, findings = await _review(release, file_path)
    report_url = util.as_url(report.selected_path, project_key=project_key, version_key=version_key, rel_path=file_path)
    _review_summary(block, review_task, findings, report_url)

    block.h2["Content"]
    breakdown = await _breakdown(base_path, file_path)
    block.h3["Components"]
    if breakdown is None:
        block.p["This SBOM could not be read, so its components cannot be shown."]
    else:
        _components_section(block, breakdown)
    _license_section(block, task, findings.get("licenses"), findings.get("licenses-optional"))
    _maintenance_section(block, findings.get("risk"), review_task, release.is_embargoed)

    block.h2["Quality"]
    if structure := findings.get("structure"):
        block.h3("#sbom-review-structure")[_review_badge(), "SBOM structure"]
        block.p[structure.message]
    # The quality checks all read from the score task, so until it has run there is nothing to show
    if task_result is None:
        block.p[_score_unavailable(task)]
    else:
        _conformance_section(block, task_result)
        _outdated_tool_section(block, task_result)
        _cyclonedx_cli_errors(block, task_result)

    return await template.blank("SBOM report", content=block.collect())


async def _score_task(
    file_path: str, project: safe.ProjectKey, release: sql.Release, version: safe.VersionKey
) -> sql.Task | None:
    async with db.session() as data:
        via = sql.validate_instrumented_attribute
        tasks = (
            await data.task(
                project_key=str(project),
                version_key=str(version),
                revision_number=release.latest_revision_number,
                task_type=sql.TaskType.SBOM_TOOL_SCORE,
                primary_rel_path=file_path,
            )
            .order_by(sql.sqlmodel.desc(via(sql.Task.completed)))
            .all()
        )
        return tasks[0] if (len(tasks) > 0) else None


async def _breakdown(base_path: safe.StatePath, sbom_rel_path: safe.RelPath) -> sbom.models.components.Breakdown | None:
    abs_path = (base_path / sbom_rel_path).path
    try:
        bundle = await asyncio.to_thread(sbom.utilities.path_to_bundle, abs_path)
    except Exception:
        # A malformed SBOM is the author's to fix, so say so on the page rather than erroring out.
        # The parser gives no single error to catch, and anything it throws means the same thing here
        log.exception(f"Could not read SBOM at {sbom_rel_path}")
        return None
    return sbom.components.breakdown(bundle.bom)


def _component_label(item: sbom.models.components.Item) -> str:
    return item.name if (item.version is None) else f"{item.name} {item.version}"


def _components_section(
    block: htm.Block,
    breakdown: sbom.models.components.Breakdown,
) -> None:
    if breakdown.subject is not None:
        block.p["This SBOM describes ", htm.strong[_component_label(breakdown.subject)], "."]

    if breakdown.total == 0:
        block.p["This SBOM does not declare any components."]
        return

    component_word = "component" if (breakdown.total == 1) else "components"
    type_word = "type" if (len(breakdown.groups) == 1) else "types"
    block.p[f"{breakdown.total} {component_word} of {len(breakdown.groups)} {type_word}:"]

    for group in breakdown.groups:
        block.append(
            htm.details(".mb-3.rounded")[
                htm.summary[
                    htm.span(".badge.bg-secondary.me-2.font-monospace")[str(len(group.items))],
                    htm.strong[group.component_type.capitalize()],
                ],
                _components_table(group.items),
            ]
        )


def _components_table(
    items: list[sbom.models.components.Item],
) -> htm.Element:
    rows = [
        htm.tr[
            htm.td[item.name],
            htm.td[item.version or "-"],
            htm.td[_licenses_cell(item.license_choices)],
            htm.td[htm.code[item.purl] if item.purl else "-"],
        ]
        for item in items
    ]
    return htm.table(".table.table-sm.table-bordered.table-striped")[
        htm.thead[htm.tr[htm.th["Name"], htm.th["Version"], htm.th["Licenses"], htm.th["PURL"]]],
        htm.tbody[*rows],
    ]


def _conformance_section(block: htm.Block, task_result: results.SBOMToolScore) -> None:
    block.h3["Conformance report"]
    warnings = [sbom.models.conformance.MissingAdapter.validate_python(json.loads(w)) for w in task_result.warnings]
    errors = [sbom.models.conformance.MissingAdapter.validate_python(json.loads(e)) for e in task_result.errors]
    if warnings:
        block.h4[htm.icon("exclamation-triangle-fill", ".me-2.text-warning"), "Warnings"]
        _missing_table(block, warnings)

    if errors:
        block.h4[htm.icon("x-octagon-fill", ".me-2.text-danger"), "Errors"]
        _missing_table(block, errors)

    if not (warnings or errors):
        block.p["No NTIA 2021 minimum data field conformance warnings or errors found."]


def _cyclonedx_cli_errors(block: htm.Block, task_result: results.SBOMToolScore):
    block.h3["CycloneDX CLI validation errors"]
    if task_result.cli_errors:
        block.pre["\n".join(task_result.cli_errors)]
    else:
        block.p["No CycloneDX CLI validation errors found."]


def _detail_table(components: list[str | None]):
    return htm.table(".table.table-sm.table-bordered.table-striped")[
        htm.tbody[[htm.tr[htm.td[comp]] for comp in components if comp is not None]],
    ]


def _choice_badges(choice: sbom.models.licenses.Choice) -> list[htm.Element]:
    # A single licence, or an AND that all applies, shows one badge for the whole expression. An OR
    # ATR resolved shows the chosen half in its category colour and the halves it set aside drained
    # of colour, so a reader sees what was on offer without the alternatives reading as a verdict
    name = choice.expression if (choice.chosen is None) else choice.chosen
    if choice.any_unknown:
        name = f"{name} (unrecognised license)"
    if choice.chosen is None:
        return [_license_badge(name, choice.category)]
    return [
        _license_badge(name, choice.category),
        *(_license_alternative_badge(other, category) for other, category in choice.alternatives),
    ]


def _license_alternative_badge(name: str, category: sbom.models.licenses.Category) -> htm.Element:
    # The category box keeps its letter but loses its colour, marking a licence ATR could have used
    # but set aside in favour of a friendlier half of the same OR
    return htm.div(".d-flex.align-items-center.text-muted")[
        htm.span(".badge.me-2.bg-secondary.bg-opacity-25.text-dark")[str(category)],
        name,
    ]


def _license_badge(name: str, category: sbom.models.licenses.Category) -> htm.Element:
    return htm.div(".d-flex.align-items-center")[
        htm.span(f".badge.me-2{_license_category_style(category)}")[str(category)],
        name,
    ]


def _license_category_style(category: sbom.models.licenses.Category) -> str:
    match category:
        case sbom.models.licenses.Category.A:
            return ".bg-success"
        case sbom.models.licenses.Category.B:
            return ".bg-warning.text-dark"
        case sbom.models.licenses.Category.X:
            return ".bg-danger"


def _license_group_label(category: sbom.models.licenses.Category, any_unknown: bool, optional: bool) -> str:
    if optional:
        label = f"Optional dependency with category {category!s} license"
    else:
        label = f"Category {category!s}"
    return f"{label} (unrecognised license)" if any_unknown else label


def _license_section(
    block: htm.Block,
    task: sql.Task | None,
    finding: sql.CheckResult | None = None,
    optional_finding: sql.CheckResult | None = None,
) -> None:
    block.h3("#sbom-review-licenses")["Licenses"]
    # The licence issues come from the score, so without one there is nothing to list
    task_result = _score_result(task)
    block.p[
        "Categories follow the ",
        htm.a(href="https://www.apache.org/legal/resolved.html")["ASF third party license policy"],
        " and are read from the license strings that the SBOM tool wrote into this file. A project can declare"
        " its license wrongly in its build file, and an SBOM tool can map a license name to the wrong"
        " identifier. A license that ATR does not recognise is treated as Category X. Check anything unexpected"
        " against the upstream project, and report a wrong declaration to that project, a wrong mapping to the"
        " SBOM tool, and a correctly spelled license that ATR fails to place, or places wrongly, to ",
        htm.a(href="https://github.com/apache/tooling-trusted-release/issues")["ATR"],
        ".",
    ]
    if finding is not None:
        block.p[_review_badge(), _review_label("licenses", finding)]
    if optional_finding is not None:
        block.p[_review_badge(), _review_label("licenses-optional", optional_finding)]
    if task_result is None:
        block.p[_score_unavailable(task)]
        return
    warnings = []
    errors = []
    prev_licenses = None
    if task_result.prev_licenses is not None:
        prev_licenses = _load_license_issues(task_result.prev_licenses)
    if task_result.license_warnings is not None:
        warnings = _load_license_issues(task_result.license_warnings)
    if task_result.license_errors is not None:
        errors = _load_license_issues(task_result.license_errors)
    # TODO: Rework the rendering of these since category in the table is redundant.
    if warnings:
        block.h4[htm.icon("exclamation-triangle-fill", ".me-2.text-warning"), "Warnings"]
        _license_table(block, warnings, prev_licenses)

    if errors:
        block.h4[htm.icon("x-octagon-fill", ".me-2.text-danger"), "Errors"]
        _license_table(block, errors, prev_licenses)

    if not (warnings or errors):
        block.p["No license warnings or errors found."]


def _license_table(
    block: htm.Block,
    items: list[sbom.models.licenses.Issue],
    prev: list[sbom.models.licenses.Issue] | None,
) -> None:
    warning_rows = [
        htm.tr[
            htm.td[
                label
                if (len(components) == 0)
                else htm.details[
                    htm.summary[label],
                    htm.div[htm.p(".mb-1")[text] if text else None, _detail_table(components)],
                ]
            ],
            htm.td[f"{count!s} {f'({new!s} new, {updated!s} changed)' if (new or updated) else ''}"],
        ]
        for label, count, new, updated, components, text in _license_tally(items, prev)
    ]
    block.table(".table.table-sm.table-bordered.table-striped")[
        htm.thead[htm.tr[htm.th["License Category"], htm.th["Count"]]],
        htm.tbody[*warning_rows],
    ]


# TODO: Update this to return either a block or something we can use later in a block for styling reasons
def _license_tally(
    items: list[sbom.models.licenses.Issue],
    old_issues: list[sbom.models.licenses.Issue] | None,
) -> list[tuple[str, int, int | None, int | None, list[str | None], str | None]]:
    # Grouped by category, whether the license was recognised, and whether it's an optional
    # Category X dependency, which comes with a reminder to make sure it's there on purpose
    counts: dict[tuple[sbom.models.licenses.Category, bool, bool], int] = {}
    components: dict[tuple[sbom.models.licenses.Category, bool, bool], list[str | None]] = {}
    new_counts: dict[tuple[sbom.models.licenses.Category, bool, bool], int] = {}
    updated_counts: dict[tuple[sbom.models.licenses.Category, bool, bool], int] = {}
    old_map = {lic.component_name: (lic.license_expression, lic.category) for lic in old_issues} if old_issues else None
    for item in items:
        optional = (item.scope == "optional") and (item.category == sbom.models.licenses.Category.X)
        key = (item.category, item.any_unknown, optional)
        counts[key] = counts.get(key, 0) + 1
        text = str(item)
        name = text[0].upper() + text[1:]
        if old_map is not None:
            if item.component_name not in old_map:
                new_counts[key] = new_counts.get(key, 0) + 1
                name = f"{name} (new)"
            elif item.license_expression != old_map[item.component_name][0]:
                updated_counts[key] = updated_counts.get(key, 0) + 1
                name = f"{name} (previously {old_map[item.component_name][0]} - Category {
                    str(old_map[item.component_name][1]).upper()
                })"
        if key not in components:
            components[key] = [name]
        else:
            components[key].append(name)
    return [
        (
            _license_group_label(*key),
            count,
            new_counts.get(key, 0) if (old_issues is not None) else None,
            updated_counts.get(key, 0) if (old_issues is not None) else None,
            components.get(key, []),
            "Make sure including the following dependencies is intentional." if key[2] else None,
        )
        for key, count in sorted(counts.items(), key=lambda kv: (kv[0][0].value, *kv[0][1:]))
    ]


def _licenses_cell(choices: list[sbom.models.licenses.Choice]) -> htm.Element | str:
    if not choices:
        return "-"
    badges = [badge for choice in choices for badge in _choice_badges(choice)]
    return htm.div(".d-flex.flex-column.gap-1")[*badges]


def _load_license_issues(issues: list[str]) -> list[sbom.models.licenses.Issue]:
    return [sbom.models.licenses.Issue.model_validate(json.loads(i)) for i in issues]


def _maintenance_details(item: dict[str, Any]) -> htm.Element:
    observations = (
        ("Criticality", "criticality"),
        ("Health", "health"),
        ("Health inputs observed (of 4)", "health_inputs"),
        ("Contributor distribution (DDS)", "dds"),
        ("Governance files (of 3)", "governance_files"),
        ("Average package ranking", "rankings_average"),
        ("Repository URL", "repository_url"),
        ("Inferred mirror", "inferred_mirror"),
    )
    return htm.details[
        htm.summary["Score and source details"],
        _review_table(
            ["Observation", "Value"],
            [htm.tr[htm.th[label], htm.td[_review_value(item.get(key))]] for label, key in observations],
        ),
    ]


def _maintenance_section(
    block: htm.Block, finding: sql.CheckResult | None, task: sql.Task | None, embargoed: bool
) -> None:
    block.h3("#sbom-review-risk")["Maintenance"]
    if finding is None:
        if embargoed:
            block.p["Maintenance lookups are skipped for embargoed releases."]
        elif (task is not None) and (task.status == sql.TaskStatus.COMPLETED):
            block.p["No maintenance concern recorded. Coverage is unavailable for this review."]
        else:
            block.p[_review_status(task)]
        return
    data = finding.data
    block.p(".border-top.border-bottom.py-2")[
        f"{data['scored']}/{data['packages']} packages in the SBOM were given risk scores."
    ]
    block.p[_review_badge(), _review_label("risk", finding)]
    rows = [
        htm.tr[
            htm.td[
                htm.code[item["key"].removeprefix("pkg:")],
                htm.details[
                    htm.summary["Package URLs and versions"],
                    [htm.div[htm.code[purl]] for purl in item["source_purls"]],
                ],
            ],
            htm.td[f"{item['risk']:.3f}"],
            htm.td[
                htm.div[f"Repository archived: {_review_value(item.get('archived'))}"],
                htm.div[f"Active maintainers: {_review_value(item.get('active_maintainers'))}"],
                htm.div[f"Latest release: {_review_value(item.get('latest_release_at'))}"],
                _maintenance_details(item),
            ],
        ]
        for item in data["risks"]
    ]
    block.table(".table.table-sm.table-bordered.table-striped")[
        htm.thead[htm.tr[htm.th["Maintenance risk"], htm.th["Count"]]],
        htm.tbody[
            htm.tr[
                htm.td[
                    htm.details[
                        htm.summary[f"Over {data['threshold']:g}"],
                        htm.div[_review_table(["Package", "Risk (rounded)", "Supporting observations"], rows)],
                    ],
                ],
                htm.td[str(data["risk_count"])],
            ],
        ],
    ]
    if data["risks_truncated"]:
        block.p(".small.text-muted")[
            f"These are the top {len(rows)} riskiest dependencies over {data['threshold']:g}. "
            f"There are {data['risk_count']} total dependencies over {data['threshold']:g} risk."
        ]


def _missing_table(block: htm.Block, items: list[sbom.models.conformance.Missing]) -> None:
    warning_rows = [
        htm.tr[
            htm.td[
                kind.upper()
                if (len(components) == 0)
                else htm.details[htm.summary[kind.upper()], htm.div[_detail_table(components)]]
            ],
            htm.td[prop],
            htm.td[str(count)],
        ]
        for kind, prop, count, components in _missing_tally(items)
    ]
    block.table(".table.table-sm.table-bordered.table-striped")[
        htm.thead[htm.tr[htm.th["Kind"], htm.th["Property"], htm.th["Count"]]],
        htm.tbody[*warning_rows],
    ]


def _missing_tally(items: list[sbom.models.conformance.Missing]) -> list[tuple[str, str, int, list[str | None]]]:
    counts: dict[tuple[str, str], int] = {}
    components: dict[tuple[str, str], list[str | None]] = {}
    for item in items:
        key = (getattr(item, "kind", ""), getattr(getattr(item, "property", None), "name", ""))
        counts[key] = counts.get(key, 0) + 1
        if key not in components:
            components[key] = [str(item)]
        elif item.kind == "missing_component_property":
            components[key].append(str(item))
    return sorted(
        [(item, prop, count, components.get((item, prop), [])) for (item, prop), count in counts.items()],
        key=lambda kv: (kv[0], kv[1]),
    )


def _outdated_tool_section(block: htm.Block, task_result: results.SBOMToolScore):
    block.h3["Outdated tools"]
    if task_result.outdated:
        outdated = []
        if isinstance(task_result.outdated, str):
            # Older version, only checked one tool
            outdated = [sbom.models.tool.OutdatedAdapter.validate_python(json.loads(task_result.outdated))]
        elif isinstance(task_result.outdated, list):
            # Newer version, checked multiple tools
            outdated = [sbom.models.tool.OutdatedAdapter.validate_python(json.loads(o)) for o in task_result.outdated]
        if len(outdated) == 0:
            block.p["No outdated tools found."]
        for result in outdated:
            if result.kind == "tool":
                if "Apache Trusted Releases" in result.name:
                    block.p[
                        f"""The last version of ATR used on this SBOM was
                            {result.used_version} but ATR is currently version
                            {result.available_version}."""
                    ]
                else:
                    block.p[
                        f"""The {result.name} is outdated. The used version is
                            {result.used_version} and the available version is
                            {result.available_version}."""
                    ]
            else:
                if (result.kind == "missing_metadata") or (result.kind == "missing_timestamp"):
                    # These both return without checking any further tools as they prevent checking
                    block.p[
                        f"""There was a problem with the SBOM detected when trying to
                            determine if any tools were outdated:
                            {result.kind.upper()}."""
                    ]
                else:
                    block.p[
                        f"""There was a problem with the SBOM detected when trying to
                            determine if the {result.name} is outdated:
                            {result.kind.upper()}."""
                    ]
    else:
        block.p["No outdated tools found."]


def _phase_nav(block: htm.Block, release: sql.Release) -> None:
    back_url = ""
    back_anchor = ""
    phase: Literal["COMPOSE", "VOTE"] = "COMPOSE"
    match release.phase:
        case sql.ReleasePhase.RELEASE_CANDIDATE_DRAFT:
            back_url = util.as_url(compose.selected, project_key=release.project.key, version_key=release.version)
            back_anchor = f"Compose {release.project.short_display_name} {release.version}"
            phase = "COMPOSE"
        case sql.ReleasePhase.RELEASE_CANDIDATE:
            back_url = util.as_url(vote.selected, project_key=release.project.key, version_key=release.version)
            back_anchor = f"Vote on {release.project.short_display_name} {release.version}"
            phase = "VOTE"

    render.html_nav(
        block,
        back_url=back_url,
        back_anchor=back_anchor,
        phase=phase,
    )


async def _review(release: sql.Release, file_path: safe.RelPath) -> tuple[sql.Task | None, dict[str, sql.CheckResult]]:
    async with db.session() as data:
        via = sql.validate_instrumented_attribute
        task = (
            await data.task(
                project_key=release.project_key,
                version_key=release.version,
                revision_number=release.latest_revision_number,
                task_type=sql.TaskType.SBOM_REVIEW,
                primary_rel_path=str(file_path),
            )
            .order_by(via(sql.Task.added).desc(), via(sql.Task.id).desc())
            .limit(1)
            .get()
        )
        rows = await interaction.check_results_for_revision(
            release.safe_project_key,
            release.safe_version_key,
            release.safe_latest_revision_number,
            checker="atr.tasks.checks.sbom.review",
            rel_path=str(file_path),
            member=False,
            statuses=[sql.CheckResultStatus.CONCERN, sql.CheckResultStatus.EXCEPTION],
            caller_data=data,
        )
    findings = {}
    for row in rows:
        kind = "exception" if (row.status == sql.CheckResultStatus.EXCEPTION) else row.data.get("finding", "structure")
        findings.setdefault(kind, row)
    return task, findings


def _review_badge(status: sql.CheckResultStatus = sql.CheckResultStatus.CONCERN) -> htm.Element:
    colour = "warning" if (status == sql.CheckResultStatus.CONCERN) else "danger"
    return htm.span(f".badge.bg-{colour}-subtle.text-{colour}-emphasis.fw-medium.me-2")[status.value.capitalize()]


def _review_label(kind: str, finding: sql.CheckResult) -> str:
    data = finding.data
    if kind in {"licenses", "licenses-optional"}:
        which = "optional " if (kind == "licenses-optional") else ""
        count = util.plural(data["license_count"], f"{which}dependency", f"{which}dependencies")
        return f"Category X licences in {count}."
    if kind == "risk":
        return f"{util.plural(data['risk_count'], 'package')} with maintenance risk above {data['threshold']:g}."
    return finding.message


def _review_status(task: sql.Task | None) -> str:
    if task is None:
        return "SBOM review has not run for this revision."
    match task.status:
        case sql.TaskStatus.QUEUED:
            return "SBOM review is queued."
        case sql.TaskStatus.ACTIVE:
            return "SBOM review is running."
        case sql.TaskStatus.COMPLETED:
            return "SBOM review completed for this revision."
        case sql.TaskStatus.FAILED | sql.TaskStatus.BROKEN:
            return "SBOM review did not complete."


def _review_summary(
    block: htm.Block, task: sql.Task | None, findings: dict[str, sql.CheckResult], report_url: str
) -> None:
    count = sum(row.status == sql.CheckResultStatus.CONCERN for row in findings.values())
    with block.block(htm.div(".atr-sbom-review")) as summary:
        summary.h3(".mt-0")[f"SBOM review · {util.plural(count, 'concern')} recorded"]
        rows = [
            htm.tr[
                htm.td(".text-nowrap")[_review_badge(findings[kind].status)],
                htm.td[
                    # Both licence findings are explained in the one licences section
                    htm.a(
                        href=report_url if (kind == "exception") else f"#sbom-review-{kind.removesuffix('-optional')}"
                    )[_review_label(kind, findings[kind])]
                ],
            ]
            for kind in ("licenses", "licenses-optional", "risk", "structure", "exception")
            if kind in findings
        ]
        if rows:
            summary.append(_review_table(["Status", "Finding"], rows))
        summary.p(".small.mb-0")[_review_status(task), " ", htm.a(href=report_url)["View check report"]]


def _review_table(headers: list[str], rows: list[htm.Element]) -> htm.Element:
    return htm.table(".table.table-sm.atr-sbom-table")[
        htm.thead[htm.tr[[htm.th(scope="col")[header] for header in headers]]],
        htm.tbody[*rows],
    ]


def _review_value(value: Any) -> str:
    if value is None:
        return "Unknown"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return f"{value:.3f}" if isinstance(value, float) else str(value)


def _score_result(task: sql.Task | None) -> results.SBOMToolScore | None:
    if task is None:
        return None
    return task.result if isinstance(task.result, results.SBOMToolScore) else None


def _score_unavailable(task: sql.Task | None) -> str:
    # Why there is no score to read. Says something only where _score_result found nothing
    if task is None:
        return "No SBOM score found."
    if (task.status == sql.TaskStatus.QUEUED) or (task.status == sql.TaskStatus.ACTIVE):
        return "SBOM score is being computed."
    if task.status == sql.TaskStatus.FAILED:
        return f"SBOM score task failed: {task.error}"
    return "No SBOM score found."
