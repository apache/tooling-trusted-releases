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

import collections
import re
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final, Literal

import htpy

import atr.config as config
import atr.construct as construct
import atr.get as get
import atr.htm as htm
import atr.models.attestable as attestable
import atr.models.github as github
import atr.models.safe as safe
import atr.models.sql as sql
import atr.storage.datatypes as datatypes
import atr.strings as strings
import atr.util as util

type Phase = Literal["COMPOSE", "VOTE", "FINISH"]

BANNER_STATUS: Final[sql.CheckResultStatus] = sql.CheckResultStatus.EXCEPTION

CELL_TEXT_CLASS: Final[dict[sql.CheckResultStatus, str]] = {
    sql.CheckResultStatus.SUGGESTION: "atr-text-suggestion",
    sql.CheckResultStatus.CONCERN: "atr-text-concern",
    sql.CheckResultStatus.BLOCKER: "atr-text-blocker",
}

COLUMN_HEADERS: Final[dict[sql.CheckResultStatus, str]] = {
    sql.CheckResultStatus.SUGGESTION: "Suggestions",
    sql.CheckResultStatus.CONCERN: "Concerns",
    sql.CheckResultStatus.BLOCKER: "Blockers",
}

HIDDEN_STATUSES: Final[tuple[sql.CheckResultStatus, ...]] = (sql.CheckResultStatus.NOTE,)

PATH_STYLE_CLASS: Final[dict[sql.CheckResultStatus, str]] = {
    sql.CheckResultStatus.BLOCKER: "atr-text-blocker",
    sql.CheckResultStatus.EXCEPTION: "text-danger",
    sql.CheckResultStatus.CONCERN: "atr-text-concern",
    sql.CheckResultStatus.SUGGESTION: "atr-text-suggestion",
}

TABLE_STATUSES: Final[tuple[sql.CheckResultStatus, ...]] = (
    sql.CheckResultStatus.SUGGESTION,
    sql.CheckResultStatus.CONCERN,
    sql.CheckResultStatus.BLOCKER,
)

_CHECKBOX_ID_SANITIZE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9]+")

_NON_NOTE_STATUSES: Final[tuple[sql.CheckResultStatus, ...]] = (
    sql.CheckResultStatus.SUGGESTION,
    sql.CheckResultStatus.CONCERN,
    sql.CheckResultStatus.BLOCKER,
    sql.CheckResultStatus.EXCEPTION,
)

_PROMINENT_CHECKERS: Final[dict[str, str | None]] = {
    "atr.tasks.checks.paths.check_source": None,
    "atr.tasks.checks.sbom.check": "Consider creating an SBOM.",
}

_SEVERITY_ORDER: Final[tuple[sql.CheckResultStatus, ...]] = (
    sql.CheckResultStatus.BLOCKER,
    sql.CheckResultStatus.EXCEPTION,
    sql.CheckResultStatus.CONCERN,
    sql.CheckResultStatus.SUGGESTION,
    sql.CheckResultStatus.NOTE,
)

_STATUS_BADGE_CLASSES: Final[dict[sql.CheckResultStatus, str]] = {
    sql.CheckResultStatus.SUGGESTION: ".atr-bg-suggestion",
    sql.CheckResultStatus.CONCERN: ".atr-bg-concern",
    sql.CheckResultStatus.BLOCKER: ".atr-bg-blocker",
    sql.CheckResultStatus.EXCEPTION: ".atr-bg-exception",
}

_STATUS_LABELS: Final[dict[sql.CheckResultStatus, str]] = {
    sql.CheckResultStatus.SUGGESTION: "suggestion",
    sql.CheckResultStatus.CONCERN: "concern",
    sql.CheckResultStatus.BLOCKER: "blocker",
    sql.CheckResultStatus.EXCEPTION: "exception",
}


def archived_project_banner(project: sql.Project, message: str = "") -> htm.Element | None:
    if not project.is_archived:
        return None
    return htm.div(".alert.alert-warning.mb-4")[f"This project is archived. {message}"]


def cap_link() -> htm.Element:
    return htm.a(href=config.get().CAP_API_BASE_URL, target="_blank", rel="noopener")[
        "ASF Contingent Approval Provider (CAP)"
    ]


def code_list(names: list[str]) -> list[htm.Element | str]:
    """Each name as code, with commas between them."""
    items: list[htm.Element | str] = []
    for name in names:
        items.extend([", ", htm.code[name]])
    return items[1:]


def commit_hash(commits: Sequence[attestable.ArchiveSourceV2]) -> htm.Element | None:
    if (link := commit_link(commits)) is None:
        return None
    return htm.p[htm.strong[f"{strings.COMMIT_HASH_LABEL}:"], " ", link]


def commit_link(commits: Sequence[attestable.ArchiveSourceV2]) -> htm.Element | None:
    """The commits from source.commits, each one linked, and named by repository when there are several."""
    if not commits:
        return None
    links: list[htm.Element | str] = []
    for archive_source in commits:
        link = htm.code[archive_source.commit]
        if archive_source.repository:
            repository = urllib.parse.quote(archive_source.repository)
            link = htm.a(href=f"https://github.com/{repository}/commit/{archive_source.commit}")[link]
        if len(commits) > 1:
            link = htm.span[archive_source.repository, " ", link]
        links.extend([", ", link])
    return htm.span[links[1:]]


def embargoed_badge(release: sql.Release) -> htm.Element | None:
    if not release.is_embargoed:
        return None
    return htm.span(".badge.text-bg-danger")["Embargoed release"]


def highest_severity(
    counts: Mapping[sql.CheckResultStatus, int],
) -> sql.CheckResultStatus | None:
    for status in _SEVERITY_ORDER:
        if counts.get(status, 0) > 0:
            return status
    return None


def html_concerns_noted_checkboxes(
    groups: Sequence[util.ConcernGroup],
    checked: Iterable[str] = (),
) -> htm.Element:
    if not groups:
        raise ValueError("groups must be non-empty")
    checked_set = set(checked)
    boxes: list[htm.Element] = []
    for index, group in enumerate(groups):
        sanitized = _CHECKBOX_ID_SANITIZE.sub("_", group.checker)
        checkbox_id = f"concerns_noted_{index}_{sanitized}"
        label_text = f"{group.label} ({group.count})"
        attrs: dict[str, Any] = {
            "type": "checkbox",
            "name": "concerns_noted",
            "id": checkbox_id,
            "value": group.checker,
            "class_": "form-check-input",
        }
        if group.checker in checked_set:
            attrs["checked"] = True
        boxes.append(
            htm.div(".form-check.form-check-inline")[
                htpy.input(**attrs),
                htpy.label(for_=checkbox_id, class_="form-check-label")[label_text],
            ]
        )

    helper = htm.div(".form-text.mt-1")[
        "Each concern group must have been manually reviewed. Checking a box asserts that the review was done."
    ]
    group_attrs: dict[str, Any] = {
        "id": "concerns_noted",
        "role": "group",
        "aria_label": "Concerns noted",
    }
    return htpy.div(**group_attrs)[
        htm.div(".d-flex.flex-wrap.gap-3")[boxes],
        helper,
    ]


def html_nav(container: htm.Block, back_url: str, back_anchor: str, phase: Phase) -> None:
    classes = ".d-flex.justify-content-between.align-items-center"
    block = htm.Block(htm.p, classes=classes)
    block.a(".atr-back-link", href=back_url)[f"← Back to {back_anchor}"]
    container.append(block)
    card = htm.Block(htm.div, classes=".card-body.text-center.d-flex.flex-column.justify-content-center.float-end")
    span = htm.Block(htm.div, classes=".atr-phase-themed.mb-2")

    def _phase(actual: Phase, expected: Phase) -> None:
        match expected:
            case "COMPOSE":
                symbol = "①"
                phase_number = "one"
            case "VOTE":
                symbol = "②"
                phase_number = "two"
            case "FINISH":
                symbol = "③"
                phase_number = "three"
        if actual == expected:
            span.strong(f".atr-phase-{phase_number}.atr-phase-symbol")[symbol]
        else:
            span.span(".atr-phase-symbol-other")[symbol]

    def _phase_title(actual: Phase) -> None:
        match actual:
            case "COMPOSE":
                title = "Compose"
                phase_number = "one"
            case "VOTE":
                title = "Vote"
                phase_number = "two"
            case "FINISH":
                title = "Finish"
                phase_number = "three"
        span.span(f".atr-phase-{phase_number}.atr-phase-label")[title]

    _phase(phase, "COMPOSE")
    span.span(".atr-phase-arrow")["→"]
    _phase(phase, "VOTE")
    span.span(".atr-phase-arrow")["→"]
    _phase(phase, "FINISH")

    card.append(span.collect(separator=" "))

    span = htm.Block(htm.div, classes=".atr-phase-themed")
    _phase_title(phase)

    card.append(span.collect(separator=" "))
    container.append(card.collect(separator=" "))


def html_nav_phase(block: htm.Block, project: str, version: str, staging: bool) -> None:
    label: Phase
    route, label = (get.compose.selected, "COMPOSE")
    if not staging:
        route, label = (get.finish.selected, "FINISH")
    html_nav(
        block,
        util.as_url(
            route,
            project_key=project,
            version_key=version,
        ),
        back_anchor=f"{label.title()} {project} {version}",
        phase=label,
    )


def html_page_nav(container: htm.Block, *, aria_label: str, previous_url: str | None, next_url: str | None) -> None:
    container.append(
        htpy.nav(aria_label=aria_label)[
            htpy.ul(".pagination")[_page_link("Previous", previous_url), _page_link("Next", next_url)]
        ]
    )


def html_recipients_cc_bcc_table(
    recipients: list[str],
    selected_cc: set[str] | None = None,
    selected_bcc: set[str] | None = None,
    locked_cc: set[str] | None = None,
    locked_bcc: set[str] | None = None,
    *,
    cc_name: str = "email_cc",
    bcc_name: str = "email_bcc",
) -> htm.Element:
    # Locked entries render checked and disabled; disabled checkboxes don't
    # submit, so callers reconstruct those recipients server-side.
    selected_cc = selected_cc or set()
    selected_bcc = selected_bcc or set()
    locked_cc = locked_cc or set()
    locked_bcc = locked_bcc or set()
    header = htpy.thead[
        htpy.tr[
            htpy.th(".text-center.atr-checkbox-col")["CC"],
            htpy.th(".text-center.atr-checkbox-col")["BCC"],
            htpy.th["Recipient"],
        ]
    ]
    rows = []
    for recipient in recipients:
        cc_attrs: dict[str, str] = {
            "type": "checkbox",
            "name": cc_name,
            "value": recipient,
            "class_": "form-check-input",
        }
        if (recipient in selected_cc) or (recipient in locked_cc):
            cc_attrs["checked"] = ""
        if recipient in locked_cc:
            cc_attrs["disabled"] = ""
        bcc_attrs: dict[str, str] = {
            "type": "checkbox",
            "name": bcc_name,
            "value": recipient,
            "class_": "form-check-input",
        }
        if (recipient in selected_bcc) or (recipient in locked_bcc):
            bcc_attrs["checked"] = ""
        if recipient in locked_bcc:
            bcc_attrs["disabled"] = ""
        rows.append(
            htpy.tr[
                htpy.td(".text-center.atr-checkbox-col")[htpy.input(**cc_attrs)],
                htpy.td(".text-center.atr-checkbox-col")[htpy.input(**bcc_attrs)],
                htpy.td[recipient],
            ]
        )
    # The page script finds the grid by this attribute, to keep each row to one of cc or bcc
    return htpy.table(".table.table-bordered.mb-0", data_cc_bcc_grid="")[header, htpy.tbody[rows]]


def html_recipients_defaults_note(settings_url: str) -> htm.Element:
    return htm.div(".form-text.text-muted.mt-2")[
        "To edit the default recipients, go to the ",
        htm.a(href=settings_url)["project settings"],
        ".",
    ]


def html_recipients_to_radios(
    recipients: list[str],
    default_to: str | None = None,
    documentation: str | None = None,
    field_name: str = "email_to",
) -> htm.Element:
    radios = []
    for recipient in recipients:
        radio_id = f"{field_name}_{recipient.replace('@', '_').replace('.', '_')}"
        radio_attrs: dict[str, str] = {
            "type": "radio",
            "name": field_name,
            "id": radio_id,
            "value": recipient,
            "class_": "form-check-input",
        }
        if recipient == default_to:
            radio_attrs["checked"] = ""
        radios.append(
            htpy.div(".form-check")[
                htpy.input(**radio_attrs),
                htpy.label(".form-check-label", for_=radio_id)[recipient],
            ]
        )
    container = htm.div[radios]
    if documentation is None:
        return container
    return htm.div[container, htm.div(".text-muted.mt-1.form-text")[documentation]]


def first_release_banner(kind: Literal["project", "user"] | None, project: sql.Project) -> htm.Element | None:
    # Offers the setup guidance to someone who is about to need it. It needs no dismissing, as
    # it stops appearing once the project, or the person, has a release through ATR
    match kind:
        case None:
            return None
        case "project":
            message = f"This is the first release of {project.display_name} through ATR."
            link = htm.a(
                ".alert-link", href=util.as_url(get.docs.page, path="moving-to-atr"), target="_blank", rel="noopener"
            )["Read what to check before your first release"]
        case "user":
            message = "This looks like your first release through ATR."
            link = htm.a(
                ".alert-link", href=util.as_url(get.docs.page, path="getting-started"), target="_blank", rel="noopener"
            )["Read the guidance for release managers"]
    return htm.div(".alert.alert-info.mb-4", role="alert")[message, " ", link, "."]


def publish_location_note(
    project_key: safe.ProjectKey,
    committee: sql.Committee | None,
    entered: str,
    location: str | None,
    *,
    at_start: bool,
    at_policy: bool = False,
    version: str | None = None,
    mismatch: tuple[str, str] | None = None,
    confirm_mismatch: bool = False,
) -> htm.Element:
    # Sits under a publish location field and says where the files will actually go, kept
    # up to date by publish-location-preview.js as the field changes. The start form has no
    # version until one is typed, so there the script reads it from the version field instead
    attrs: dict[str, str] = {
        "data_preview_url": util.as_url(get.start.location_preview, project_key=str(project_key)),
        "data_mode": "policy" if at_policy else ("start" if at_start else "publish"),
    }
    if version is not None:
        attrs["data_version"] = version
    # Where submitting the form is what publishes, the script asks first if the layout differs
    if confirm_mismatch:
        attrs["data_confirm_mismatch"] = "true"
    directory = construct.publish_location_directory(committee)
    error = construct.publish_location_error(entered)
    repeat = construct.publish_location_repeat(committee, entered) if committee else None
    shown = construct.publish_location_shown(
        directory, entered, location, error=error, repeat=repeat, mismatch=mismatch
    )
    shown_classes = "" if shown else ".d-none"
    known_classes = "" if location else ".d-none"
    unknown_classes = ".d-none" if (location or error) else ""
    tail = (location or "").removeprefix(directory)
    tail_classes = "" if tail else ".d-none"
    heading = "Each release will be published to" if at_policy else "Files will be published to"
    return htm.div(f"#publish-location-preview.border.rounded.bg-body-tertiary.px-3.py-2.mt-2{shown_classes}", **attrs)[
        htm.div(f"#publish-location-known{known_classes}")[
            htm.div(".small.text-muted")[heading],
            htm.div("#publish-location-path.font-monospace.text-break")[
                htm.span("#publish-location-prefix.text-muted")[directory],
                htm.span(f"#publish-location-tail.fw-bold.bg-success-subtle.px-1.rounded{tail_classes}")[tail],
            ],
        ],
        htm.div(f"#publish-location-unknown.small.text-muted{unknown_classes}")[
            "Enter a version to see where its files will be published."
        ],
        *_publish_location_alerts(directory, error, repeat, mismatch, at_policy=at_policy),
    ]


def publish_location_note_for_release(
    release: sql.Release,
    entered: str,
    location: str | None,
    mismatch: tuple[str, str] | None,
    *,
    confirm_mismatch: bool = False,
) -> htm.Element:
    return publish_location_note(
        release.safe_project_key,
        release.committee,
        entered,
        location,
        at_start=False,
        version=release.version,
        mismatch=mismatch,
        confirm_mismatch=confirm_mismatch,
    )


def render_checks_summary(
    info: datatypes.PathInfo | None, project_key: safe.ProjectKey, version_key: safe.VersionKey
) -> htm.Element | None:
    if info is None:
        return None
    if (
        (not info.checker_stats)
        and (not info.release_level_concerns)
        and (not info.release_level_exceptions)
        and (not info.release_level_blockers)
        and (not info.release_level_suggestions)
    ):
        return None

    card = htm.Block(htm.div, classes=".card.mb-4")
    card.div(".card-header")[htpy.h5(".mb-0")["Checks summary"]]

    body = htm.Block(htm.div, classes=".card-body")

    release_problems_by_checker: dict[str, list[sql.CheckResult]] = {}
    for result in info.release_level_concerns:
        release_problems_by_checker.setdefault(result.checker, []).append(result)
    for result in info.release_level_exceptions:
        release_problems_by_checker.setdefault(result.checker, []).append(result)
    for result in info.release_level_blockers:
        release_problems_by_checker.setdefault(result.checker, []).append(result)
    for result in info.release_level_suggestions:
        release_problems_by_checker.setdefault(result.checker, []).append(result)

    stats_by_checker = {stat.checker: stat for stat in info.checker_stats}
    all_checkers = sorted(
        set(release_problems_by_checker) | {stat.checker for stat in info.checker_stats},
        key=lambda checker: (checker not in _PROMINENT_CHECKERS, checker),
    )

    for index, checker in enumerate(all_checkers):
        stat = stats_by_checker.get(checker)
        release_problems = release_problems_by_checker.get(checker, [])
        body.append(_render_checker_entry(stat, release_problems, index, project_key, version_key))

    card.append(body.collect())
    return card.collect()


def workflow_upload_note(payload: github.TrustedPublisherPayload, *, show_actor: bool = True) -> htm.Element:
    """Say where a revision made by a GitHub Actions workflow came from."""
    repository_url = f"https://github.com/{urllib.parse.quote(payload.repository)}"
    details: list[htm.Element | str] = [
        "Uploaded by a GitHub Actions workflow in ",
        htm.code[payload.repository],
        " at commit ",
        htm.a(href=f"{repository_url}/commit/{urllib.parse.quote(payload.sha)}")[htm.code[payload.sha[:12]]],
    ]
    # The person who started the run, and the link to it, are shown only to people who are signed in
    if show_actor:
        details.extend([", started by ", htm.code[payload.actor], " on GitHub"])
    if show_actor and payload.run_id:
        run_url = f"{repository_url}/actions/runs/{urllib.parse.quote(payload.run_id)}"
        details.extend([" (", htm.a(href=run_url)["workflow run"], ")"])
    details.append(".")
    return htm.p(".small.text-muted.mb-2")[*details, " Workflow uploads are not reviewed before they arrive."]


def _page_link(label: str, url: str | None) -> htm.Element:
    if url is None:
        return htpy.li(".page-item.disabled")[htpy.span(".page-link")[label]]
    return htpy.li(".page-item")[htpy.a(".page-link", href=url)[label]]


def _publish_location_alerts(
    directory: str,
    error: str | None,
    repeat: tuple[str, str] | None,
    mismatch: tuple[str, str] | None,
    *,
    at_policy: bool,
) -> list[htm.Element]:
    error_classes = "" if error else ".d-none"
    repeat_classes = "" if repeat else ".d-none"
    mismatch_classes = "" if mismatch else ".d-none"
    repeated, fixed = repeat or ("", "")
    previous_version, previous_location = mismatch or ("", "")
    lead = "Your last release, " if at_policy else "This is a different layout from your last release: "
    middle = ", is in " if at_policy else " is in "
    end = ", which this default doesn't match." if at_policy else "."
    return [
        htm.div(f"#publish-location-error.small.text-danger{error_classes}")[error or ""],
        htm.div(f"#publish-location-repeat.alert.alert-warning.mt-2.mb-0.py-2{repeat_classes}", role="alert")[
            "This repeats ",
            htm.code("#publish-location-repeated")[repeated],
            ": ATR already publishes into ",
            htm.code[directory],
            ". ",
            htm.button("#publish-location-fix.btn.btn-sm.btn-outline-secondary.ms-1", type="button")[
                "Change it to ",
                htm.code("#publish-location-fixed")[fixed],
            ],
        ],
        htm.div(f"#publish-location-mismatch.alert.alert-warning.mt-2.mb-0.py-2{mismatch_classes}", role="alert")[
            lead,
            htm.span("#publish-location-previous-version")[previous_version],
            middle,
            htm.code("#publish-location-previous-path")[previous_location],
            end,
        ],
    ]


def _render_checker_entry(
    stat: datatypes.CheckerStats | None,
    release_problems: list[sql.CheckResult],
    index: int,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> htm.Element:
    checker = stat.checker if (stat is not None) else release_problems[0].checker
    prominent = checker in _PROMINENT_CHECKERS
    stripe_class = ".atr-stripe-odd" if ((index % 2) == 0) else ".atr-stripe-even"
    entry = htm.Block(htm.div if prominent else htm.details, classes=f".mb-0.p-2{stripe_class}")

    counts: collections.Counter[sql.CheckResultStatus] = stat.counts if (stat is not None) else collections.Counter()
    release_counts = collections.Counter(p.status for p in release_problems)

    summary_content: list[htm.Element | str] = []
    for status in _NON_NOTE_STATUSES:
        total = counts[status] + release_counts[status]
        if total > 0:
            summary_content.append(htpy.span(f".badge{_STATUS_BADGE_CLASSES[status]}.me-2")[str(total)])
    summary_content.append(htpy.strong[util.checker_display_name(checker)])
    if prominent:
        if cta := _PROMINENT_CHECKERS[checker]:
            summary_content.append(f" - {cta}")
        entry.div[*summary_content]
    else:
        entry.summary[*summary_content]

    files_div = htm.Block(htm.div, classes=".mt-2.atr-checks-files")
    for result in release_problems:
        files_div.div[*_render_release_problem(result)]

    if stat is not None:
        _render_stat_files(files_div, stat, project_key, version_key)

    entry.append(files_div.collect())
    return entry.collect()


def _render_release_problem(result: sql.CheckResult) -> list[htm.Element | str]:
    status = result.status
    badge_class = _STATUS_BADGE_CLASSES.get(status, ".bg-danger")
    label_word = _STATUS_LABELS.get(status, "error")
    return [
        htpy.span(f".badge{badge_class}.me-2")[util.plural(1, label_word)],
        result.message,
    ]


def _render_stat_files(
    files_div: htm.Block,
    stat: datatypes.CheckerStats,
    project_key: safe.ProjectKey,
    version_key: safe.VersionKey,
) -> None:
    all_files: set[str] = set()
    for status in _NON_NOTE_STATUSES:
        all_files |= set(stat.files.get(status, {}))
    for file_path in sorted(all_files):
        report_url = f"/report/{project_key!s}/{version_key!s}/{file_path}"
        file_content: list[htm.Element | str] = []
        for status in _NON_NOTE_STATUSES:
            count = stat.files.get(status, {}).get(file_path, 0)
            if count > 0:
                badge_class = _STATUS_BADGE_CLASSES[status]
                label_word = _STATUS_LABELS[status]
                file_content.append(htpy.span(f".badge{badge_class}.me-2")[util.plural(count, label_word)])
        file_content.append(htpy.a(href=report_url)[htpy.strong[htpy.code[file_path]]])
        files_div.div[*file_content]
