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
import pathlib
import re
from typing import Any, Final

import strictyaml

import atr.log as log
import atr.models.results as results
import atr.models.safe as safe
import atr.models.schema as schema
import atr.models.sql as sql
import atr.tasks.checks as checks
import atr.tasks.checks.license as license
import atr.tasks.task as task
import atr.util as util

# The public functions say whether an exclude pattern is broad enough to leave source files or
# documents out of a license check. Each license checker calls them for its own excludes, and
# the check here does the same for the configuration a project keeps in its archive.

INPUT_POLICY_KEYS: Final[list[str]] = ["license_check_mode"]
INPUT_EXTRA_ARGS: Final[list[str]] = []
CHECK_VERSION: Final[str] = "4"

# How a result's message names each license check
LIGHTWEIGHT_CHECK: Final[str] = "ATR's lightweight license check"
OWN_CHECK: Final[str] = "your own license check"
RAT_CHECK: Final[str] = "ATR's Apache RAT check"

# How many directories down to look for a project's own license check configuration
_CONFIG_MAX_DEPTH: Final[int] = 3
_CONFIG_MAX_SIZE: Final[int] = 400_000
_DOCUMENT_SUFFIXES: Final[tuple[str, ...]] = (".adoc", ".asciidoc", ".md", ".mdx", ".rst")
# File names that match every file in a directory
_EVERY_FILE_NAMES: Final[frozenset[str]] = frozenset({"*", "*.*", "**"})
# Patterns that exclude a whole directory tree
_EVERYTHING_PATTERNS: Final[frozenset[str]] = frozenset({"**", "."})
# A file name that matches every file of one type, such as *.md
_FILE_TYPE_NAME: Final[re.Pattern[str]] = re.compile(r"^\*(\.\w+)$")
# Characters that make a directory in a pattern more than a plain name
_GLOB_CHARACTERS: Final[frozenset[str]] = frozenset("*?[]{}")
# The patterns come from files in the archive, so we limit how many broad ones we look at in
# one list of excludes, and how many directories one can have
_BROAD_PATTERNS_MAX: Final[int] = 100
_BROAD_PATTERN_MAX_DIRECTORIES: Final[int] = 10
# strictyaml gets much slower as a list grows, and these files are a few kilobytes at most
_LICENSERC_MAX_SIZE: Final[int] = 20_000
_LICENSERC_FILENAMES: Final[frozenset[str]] = frozenset({".licenserc.yaml", ".licenserc.yml"})
_MAX_PATHS: Final[int] = 10
_POM_FILENAME: Final[str] = "pom.xml"
# License check configuration that only a project's own build reads
_PROJECT_CONFIG_FILENAMES: Final[frozenset[str]] = _LICENSERC_FILENAMES | {_POM_FILENAME}
_RAT_EXCLUDES_FILENAME: Final[str] = ".rat-excludes"
_RAT_PLUGIN_NAME: Final[str] = "apache-rat-plugin"


class ArtifactData(schema.Strict):
    broad_exclusions: int = schema.default(0)
    concerns: int = schema.default(0)
    suggestions: int = schema.default(0)


@dataclasses.dataclass(frozen=True)
class Exclusion:
    # A broad exclude pattern and the files in the archive it covers
    set_in: str
    left_out_of: str
    pattern: str
    covered: list[str]


@dataclasses.dataclass(frozen=True)
class Finding:
    status: sql.CheckResultStatus
    message: str
    data: dict[str, Any]


@dataclasses.dataclass(frozen=True)
class _BroadPattern:
    # webui/**/*.js has the directories ("webui", "**") and the suffix ".js". The suffix is ""
    # for a pattern that excludes every file
    directories: tuple[str, ...]
    suffix: str


def broad_exclusions(
    set_in: str, left_out_of: str, directory: str, patterns: list[str], files: list[str]
) -> list[Exclusion]:
    """The broad patterns in a list of excludes, each with the files it covers below the directory."""
    exclusions: dict[_BroadPattern, Exclusion] = {}
    for pattern in patterns:
        broad = _broad_pattern(pattern)
        # Two patterns can cover the same files, such as **/*.md and **/*.MD
        if (broad is None) or (broad in exclusions):
            continue
        covered = [rel_path for rel_path in files if _covers(broad, directory, rel_path)]
        exclusions[broad] = Exclusion(set_in, left_out_of, pattern, covered)
        if len(exclusions) == _BROAD_PATTERNS_MAX:
            break
    return list(exclusions.values())


async def check(args: checks.FunctionArguments) -> results.Results | None:
    """Check the broad exclusions in a project's own license check configuration."""
    recorder = await args.recorder(CHECK_VERSION)
    if not (artifact_abs_path := await recorder.abs_path()):
        return None
    if not await recorder.primary_path_is_source():
        return None

    archive_dir = await checks.resolve_archive_dir(args)
    if archive_dir is None:
        raise task.CheckRetryableError(
            "Extracted archive tree is not available",
            {"rel_path": str(args.primary_rel_path)},
        )

    log.info(f"Checking license check exclusions for {artifact_abs_path} (rel: {args.primary_rel_path})")

    settings = await recorder.settings()
    mode = settings.policy_license_check_mode
    try:
        found = await asyncio.to_thread(_check_core_logic, archive_dir, mode)
    except OSError as e:
        raise task.CheckRetryableError("Error reading the extracted archive tree", {"error": str(e)}) from e
    await record(recorder, found)
    return None


def files_in(archive_dir: safe.StatePath) -> list[str]:
    """The path of each file in the tree, relative to the archive directory."""
    return [rel_path for _file_path, rel_path in license.archive_files(archive_dir)]


def finding(archive_dir: safe.StatePath, exclusion: Exclusion) -> Finding | None:
    """What to record for a broad exclusion, or None if it covers no source file or document."""
    source_files = [
        rel_path
        for rel_path in exclusion.covered
        if license.headers_is_source_file(archive_dir.path / rel_path, rel_path)
    ]
    if source_files:
        return _finding(exclusion, sql.CheckResultStatus.CONCERN, "source file", source_files)
    documents = [rel_path for rel_path in exclusion.covered if rel_path.lower().endswith(_DOCUMENT_SUFFIXES)]
    if documents:
        return _finding(exclusion, sql.CheckResultStatus.SUGGESTION, "document", documents)
    return None


def findings(archive_dir: safe.StatePath, exclusions: list[Exclusion]) -> list[Finding]:
    found = [finding(archive_dir, exclusion) for exclusion in exclusions]
    return [each for each in found if each is not None]


def is_broad(pattern: str) -> bool:
    """Whether a pattern excludes every file, or every source file or document of one type.

    *.md, **/*.md and webui/**/*.js are broad. So are /* and /*.md, which cover the directory
    they are set in and nothing below it. docs/*.md is not, as it is for one named directory,
    and nor is src/**, as it is for one named directory tree. **/docs/*.md is broad, as it is
    for every directory of that name.
    """
    return _broad_pattern(pattern) is not None


async def record(recorder: checks.Recorder, found: list[Finding]) -> None:
    for each in found:
        if each.status == sql.CheckResultStatus.CONCERN:
            await recorder.concern(each.message, each.data)
        elif each.status == sql.CheckResultStatus.SUGGESTION:
            await recorder.suggestion(each.message, each.data)
        else:
            await recorder.note(each.message, each.data)


def _broad_pattern(pattern: str) -> _BroadPattern | None:
    """What a pattern excludes if it is broad, or None if it isn't."""
    pattern = pattern.strip()
    # A pattern starting / or ./ with no directory covers just the directory it is set in.
    # Otherwise we take it to apply in every directory
    in_every_directory = not pattern.startswith(("/", "./"))
    pattern = pattern.removeprefix("./").strip("/")
    if pattern in _EVERYTHING_PATTERNS:
        return _BroadPattern(directories=("**",), suffix="")

    *directories, file_name = pattern.split("/")
    if (not directories) and in_every_directory:
        directories = ["**"]
    if file_name in _EVERY_FILE_NAMES:
        # docs/* and docs/**/* are for one named directory
        return _BroadPattern(tuple(directories), suffix="") if (directories in ([], ["**"])) else None

    file_type = _FILE_TYPE_NAME.match(file_name)
    if (file_type is None) or (directories and ("**" not in directories)):
        return None
    if len(directories) > _BROAD_PATTERN_MAX_DIRECTORIES:
        return None
    # Only ** and plain directory names are matched
    if any(_GLOB_CHARACTERS.intersection(directory) for directory in directories if directory != "**"):
        return None

    suffix = file_type.group(1).lower()
    # We only care about types of file that should have a header
    if not (license.headers_should_check(f"file{suffix}") or (suffix in _DOCUMENT_SUFFIXES)):
        return None
    return _BroadPattern(directories=tuple(directories), suffix=suffix)


def _check_core_logic(archive_dir: safe.StatePath, mode: sql.LicenseCheckMode) -> list[Finding]:
    if not archive_dir.path.is_dir():
        raise task.CheckRetryableError("Cache directory is not available", {"archive_dir": str(archive_dir)})

    config_filenames = _config_filenames(mode)
    files = files_in(archive_dir)
    exclusions: list[Exclusion] = []
    for rel_path in files:
        path = pathlib.PurePosixPath(rel_path)
        # The first part of the path is the archive's root directory
        if len(path.parts) - 2 > _CONFIG_MAX_DEPTH:
            continue
        if path.name not in config_filenames:
            continue
        patterns = _config_patterns(path.name, _read_text(archive_dir, rel_path))
        # The patterns in a configuration file apply below its own directory
        directory = "" if (str(path.parent) == ".") else str(path.parent)
        exclusions += broad_exclusions(rel_path, OWN_CHECK, directory, patterns, files)

    found = findings(archive_dir, exclusions)
    # In RAT mode ATR checks every file itself, so the project's own configuration matters less.
    # In the other modes it could be all that looks at a file
    if mode == sql.LicenseCheckMode.RAT:
        found = [dataclasses.replace(each, status=sql.CheckResultStatus.SUGGESTION) for each in found]
    artifact_data = ArtifactData(
        broad_exclusions=len(exclusions),
        concerns=sum(1 for each in found if each.status == sql.CheckResultStatus.CONCERN),
        suggestions=sum(1 for each in found if each.status == sql.CheckResultStatus.SUGGESTION),
    )
    summary = Finding(
        status=sql.CheckResultStatus.NOTE,
        message=f"Checked {util.plural(len(exclusions), 'broad license check exclusion')},"
        f" found {len(found)} which leave out source files or documents",
        data=artifact_data.model_dump(),
    )
    return [*found, summary]


def _config_filenames(mode: sql.LicenseCheckMode) -> frozenset[str]:
    # ATR's RAT check uses a .rat-excludes file in the archive, and reports on it itself
    if mode == sql.LicenseCheckMode.RAT:
        return _PROJECT_CONFIG_FILENAMES
    return _PROJECT_CONFIG_FILENAMES | {_RAT_EXCLUDES_FILENAME}


def _config_patterns(filename: str, text: str) -> list[str]:
    if filename in _LICENSERC_FILENAMES:
        return _licenserc_patterns(text)
    if filename == _POM_FILENAME:
        return _pom_patterns(text)
    return _rat_excludes_patterns(text)


def _covers(broad: _BroadPattern, directory: str, rel_path: str) -> bool:
    if not rel_path.lower().endswith(broad.suffix):
        return False
    # A pattern applies below the directory it is set in, and "" is the top of the archive
    if directory and (not rel_path.startswith(directory + "/")):
        return False
    *file_directories, _file_name = rel_path.removeprefix(directory).strip("/").split("/")
    return _directories_match(broad.directories, file_directories)


def _directories_match(pattern_directories: tuple[str, ...], file_directories: list[str]) -> bool:
    """Whether a file's directories match those of a pattern, where ** is any number of directories.

    This goes along the pattern, keeping how many of the file's directories the pattern so far
    could account for. Take the pattern webui/**/*.js and the file webui/src/deep/view.js. It
    starts at {0}, "webui" makes it {1}, and "**" makes it {1, 2, 3}. The pattern matches when
    it can account for all of the file's directories, which here is 3.
    """
    could_account_for = {0}
    for pattern_directory in pattern_directories:
        if not could_account_for:
            return False
        if pattern_directory == "**":
            could_account_for = set(range(min(could_account_for), len(file_directories) + 1))
        else:
            could_account_for = {
                count + 1
                for count in could_account_for
                if (count < len(file_directories)) and (file_directories[count] == pattern_directory)
            }
    return len(file_directories) in could_account_for


def _finding(exclusion: Exclusion, status: sql.CheckResultStatus, kind: str, left_out: list[str]) -> Finding:
    return Finding(
        status=status,
        message=f"{exclusion.pattern} in {exclusion.set_in} is a broad exclusion, which leaves"
        f" {util.plural(len(left_out), kind)} out of {exclusion.left_out_of}",
        data={
            "set_in": exclusion.set_in,
            "left_out_of": exclusion.left_out_of,
            "pattern": exclusion.pattern,
            "files_left_out": len(left_out),
            "files": left_out[:_MAX_PATHS],
        },
    )


def _licenserc_patterns(text: str) -> list[str]:
    """The paths-ignore entries of a license-eye configuration."""
    if len(text) > _LICENSERC_MAX_SIZE:
        return []
    try:
        # Flow style, such as paths-ignore: ['dist', '**/*.md'], is common in these files
        config = strictyaml.dirty_load(text, allow_flow_style=True).data
    except strictyaml.YAMLError, AttributeError, AssertionError:
        # strictyaml raises AttributeError for a file with a control character in it, and
        # AssertionError for a mapping whose key is a list
        return []
    headers = config.get("header") if isinstance(config, dict) else None
    # The header setting is one mapping, or a list of them
    if isinstance(headers, dict):
        headers = [headers]
    if not isinstance(headers, list):
        return []
    patterns: list[str] = []
    for header in headers:
        ignored = header.get("paths-ignore") if isinstance(header, dict) else None
        if isinstance(ignored, list):
            patterns += [pattern for pattern in ignored if isinstance(pattern, str)]
    return patterns


def _pom_patterns(text: str) -> list[str]:
    """The exclude entries of the RAT plugin in a Maven POM."""
    patterns: list[str] = []
    for after_plugin_tag in _without_xml_comments(text).split("<plugin>")[1:]:
        plugin = after_plugin_tag.partition("</plugin>")[0]
        if _RAT_PLUGIN_NAME in plugin:
            # RAT 0.17 renamed exclude to inputExclude
            patterns += [pattern.strip() for pattern in re.findall(r"<(?:inputE|e)xclude>([^<]*)<", plugin)]
    return patterns


def _rat_excludes_patterns(text: str) -> list[str]:
    lines = [line.strip() for line in text.splitlines()]
    return [line for line in lines if line and (not line.startswith("#"))]


def _read_text(archive_dir: safe.StatePath, rel_path: str) -> str:
    with open(archive_dir.path / rel_path, "rb") as f:
        return f.read(_CONFIG_MAX_SIZE).decode("utf-8", errors="replace")


def _without_xml_comments(text: str) -> str:
    before, *after_comment_starts = text.split("<!--")
    return before + "".join(part.partition("-->")[2] for part in after_comment_starts)
