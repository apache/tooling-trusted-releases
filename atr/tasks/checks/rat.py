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
import os
import shlex
import subprocess
import tempfile
from typing import Final

import defusedxml
import defusedxml.ElementTree as ElementTree

import atr.attestable as attestable
import atr.config as config
import atr.constants as constants
import atr.log as log
import atr.models.attestable as models_attestable
import atr.models.checkdata as checkdata
import atr.models.results as results
import atr.models.safe as safe
import atr.models.sql as sql
import atr.rat_excludes as rat_excludes
import atr.sandbox as sandbox
import atr.tasks.checks as checks
import atr.tasks.checks.exclusions as exclusions
import atr.tasks.task as task
import atr.util as util

_CONFIG: Final = config.get()
_JAVA_MEMORY_ARGS: Final[list[str]] = [
    "-Xmx64m",
    "-XX:MaxMetaspaceSize=32m",
    "-XX:+UseSerialGC",
    "-XX:CompressedClassSpaceSize=16m",
    "-XX:-UseBASE64Intrinsics",
]

# Generated file patterns, always excluded
_GENERATED_FILE_PATTERNS: Final[list[str]] = [f"**/*{s}" for s in constants.GENERATED_FILE_SUFFIXES]

# The name of the temp file for excludes defined in release policies
_POLICY_EXCLUDES_FILENAME: Final[str] = ".atr-policy-rat-excludes"

# The name of the file that contains the exclusions for the specified archive
_RAT_EXCLUDES_FILENAME: Final[str] = ".rat-excludes"

# The name of the temp file for excludes fetched from a project's configured URL
_URL_EXCLUDES_FILENAME: Final[str] = ".atr-url-rat-excludes"

# The name of the RAT report file
_RAT_REPORT_FILENAME: Final[str] = ".atr-rat-report.xml"

# Standard exclusions, always applied explicitly
_STD_EXCLUSIONS_ALWAYS: Final[list[str]] = ["MISC", "HIDDEN_DIR", "MAC"]

# Additional exclusions when no project exclusion file is found
_STD_EXCLUSIONS_EXTENDED: Final[list[str]] = [
    "MAVEN",
    "IDEA",
    "GIT",
]
# Release policy fields which this check relies on - used for result caching
INPUT_POLICY_KEYS: Final[list[str]] = ["license_check_mode", "source_excludes_rat"]
# The resolver fetches the configured .rat-excludes URL and returns a hash of its contents, so a
# change to the fetched file busts the cached result even though the URL string is unchanged
INPUT_EXTRA_ARGS: Final[list[str]] = ["rat_excludes_hash", "rat_jar_name"]
CHECK_VERSION: Final[str] = "10"


class RatError(RuntimeError):
    pass


@dataclasses.dataclass
class _UrlExcludes:
    # The outcome of fetching a project's configured .rat-excludes URL: content on success, or an
    # error with transient telling us whether it's worth retrying
    url: str
    content: bytes | None = None
    error: str | None = None
    transient: bool = False


async def check(args: checks.FunctionArguments) -> results.Results | None:
    """Use Apache RAT to check the licenses of the files in the artifact."""
    recorder = await args.recorder(CHECK_VERSION)
    if not (artifact_abs_path := await recorder.abs_path()):
        return None
    if not await recorder.primary_path_is_source():
        log.info(f"Skipping RAT check for non-source artifact {artifact_abs_path} (rel: {args.primary_rel_path})")
        return None

    settings = await recorder.settings()
    if settings.policy_license_check_mode != sql.LicenseCheckMode.RAT:
        log.info(f"Skipping RAT check for {artifact_abs_path} (mode is {settings.policy_license_check_mode.name})")
        return None

    archive_dir = await checks.resolve_archive_dir(args)
    if archive_dir is None:
        raise task.CheckRetryableError(
            "Extracted archive tree is not available",
            {"rel_path": str(args.primary_rel_path)},
        )

    log.info(f"Checking RAT licenses for {artifact_abs_path} (rel: {args.primary_rel_path})")

    snapshot = await attestable.load(args.project_key, args.version_key, args.revision_number)
    policy = snapshot.policy if snapshot else {}
    policy_excludes = policy.get("source_excludes_rat") or []
    url_excludes = await _fetch_url_excludes(policy.get("rat_excludes_url") or "")

    try:
        await _check_core(args, recorder, archive_dir, policy_excludes, url_excludes)
    except OSError as e:
        raise task.CheckRetryableError("Error reading the extracted archive tree", {"error": str(e)}) from e

    return None


def self_test(archive_dir: str) -> str | None:
    result = _synchronous(archive_dir, [])
    return result.message if result.errors else None


async def _fetch_url_excludes(url: str) -> _UrlExcludes | None:
    # We fetch here as well as in the cache-key resolver - the resolver's fetch decides whether the
    # cached result still applies, and this one gets the rules we actually feed to RAT
    url = url.strip()
    if not url:
        return None
    try:
        content = await rat_excludes.fetch(url)
    except rat_excludes.TransientError as e:
        return _UrlExcludes(url=url, error=str(e), transient=True)
    except rat_excludes.UnavailableError as e:
        return _UrlExcludes(url=url, error=str(e), transient=False)
    if not content.strip():
        # An empty file more likely means a misconfigured URL than a deliberate no-op, so we
        # fall through to the policy excludes rather than silently suppressing them
        return None
    return _UrlExcludes(url=url, content=content)


def _broad_exclude_findings(
    archive_dir: safe.StatePath,
    result: checkdata.Rat,
    policy_excludes: list[str],
    url_excludes: _UrlExcludes | None,
) -> list[exclusions.Finding]:
    """The broad excludes given to RAT that leave out files it should check."""
    if result.errors:
        return []
    # RAT is only given one list of excludes, and the result says which
    directory = ""
    if result.excludes_source == "archive":
        # The scan root is the directory of the archive's own excludes file
        directory = "" if (result.directory == ".") else result.directory
        set_in = os.path.join(directory, _RAT_EXCLUDES_FILENAME)
        with open(os.path.join(str(archive_dir), set_in), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    elif (result.excludes_source == "url") and (url_excludes is not None) and (url_excludes.content is not None):
        set_in = "the RAT excludes URL in the release policy"
        lines = url_excludes.content.decode("utf-8", errors="replace").splitlines()
    elif result.excludes_source == "policy":
        set_in = "the RAT excludes in the release policy"
        lines = policy_excludes
    else:
        return []

    patterns = [line.strip() for line in lines if line.strip() and (not line.lstrip().startswith("#"))]
    broad = exclusions.broad_exclusions(
        set_in, exclusions.RAT_CHECK, directory, patterns, exclusions.files_in(archive_dir)
    )
    # A result's exclusions page reads these to show the excludes RAT was given
    given = {"excludes_source": result.excludes_source, "directory": result.directory}
    return [
        dataclasses.replace(found, data={**found.data, **given}) for found in exclusions.findings(archive_dir, broad)
    ]


def _build_rat_command(
    rat_jar_path: str,
    xml_output_path: str,
    excludes_file: str | None,
    apply_extended_std: bool,
) -> list[str]:
    """Build the RAT command with appropriate exclusions."""
    command = [
        "java",
        *_JAVA_MEMORY_ARGS,
        "-jar",
        rat_jar_path,
        "--output-style",
        "xml",
        "--output-file",
        xml_output_path,
        "--counter-max",
        "UNAPPROVED:-1",
        "--counter-min",
        "LICENSE_CATEGORIES:0",
        "LICENSE_NAMES:0",
        "STANDARDS:0",
    ]

    for std in _STD_EXCLUSIONS_ALWAYS:
        command.extend(["--input-exclude-std", std])

    if apply_extended_std:
        for std in _STD_EXCLUSIONS_EXTENDED:
            command.extend(["--input-exclude-std", std])

    for pattern in _GENERATED_FILE_PATTERNS:
        command.extend(["--input-exclude", pattern])

    # Exclude the output just in case
    # TODO: Check whether this file exists in the archive
    command.extend(["--input-exclude", _RAT_REPORT_FILENAME])

    if excludes_file is not None:
        command.extend(["--input-exclude", excludes_file])
        command.extend(["--input-exclude-file", excludes_file])

    command.extend(["--", "."])

    return command


async def _check_core(
    args: checks.FunctionArguments,
    recorder: checks.Recorder,
    archive_dir: safe.StatePath,
    policy_excludes: list[str],
    url_excludes: _UrlExcludes | None,
) -> None:
    result = await asyncio.to_thread(
        _synchronous,
        archive_dir=str(archive_dir),
        policy_excludes=policy_excludes,
        url_excludes=url_excludes,
        rat_jar_path=args.extra_args.get("rat_jar_path", _CONFIG.APACHE_RAT_JAR_PATH),
    )

    await _record_url_excludes(args, result, url_excludes)
    await exclusions.record(
        recorder,
        await asyncio.to_thread(_broad_exclude_findings, archive_dir, result, policy_excludes, url_excludes),
    )

    # Record individual file failures before the overall result
    for file in result.unknown_license_files:
        await recorder.concern("Unknown license", None, member_rel_path=file.name)
    for file in result.unapproved_files:
        await recorder.concern("Unapproved license", {"license": file.license}, member_rel_path=file.name)

    # Convert to dict for storage, excluding the file lists, which are already recorded
    result_data = result.model_dump(exclude={"unapproved_files", "unknown_license_files"})

    members_recorded = bool(result.unknown_license_files) or bool(result.unapproved_files)
    if result.errors and result.structural:
        await recorder.concern(result.message, result_data)
    elif result.errors:
        raise task.CheckRetryableError(result.message, result_data)
    elif (not result.valid) and (not members_recorded):
        await recorder.concern(result.message, result_data)
    else:
        await recorder.note(result.message, result_data)


async def _record_url_excludes(
    args: checks.FunctionArguments,
    result: checkdata.Rat,
    url_excludes: _UrlExcludes | None,
) -> None:
    # Stash what we actually fed to RAT from the URL as attestable data for the revision, so a
    # later analysis can see what was applied. Only when the URL was the effective source -
    # an archive .rat-excludes wins, and a transient failure gets recorded by the retry instead
    if (url_excludes is None) or (result.excludes_source != "url") or url_excludes.transient:
        return
    if url_excludes.error is not None:
        record = models_attestable.RatExcludesRecordV2(url=url_excludes.url, error=url_excludes.error)
    else:
        content = url_excludes.content or b""
        record = models_attestable.RatExcludesRecordV2(
            url=url_excludes.url,
            content_hash=rat_excludes.content_hash(content),
            content=content.decode("utf-8", errors="replace"),
        )
    await attestable.write_rat_excludes_data(
        args.project_key,
        args.version_key,
        args.revision_number,
        str(args.primary_rel_path or ""),
        record,
    )


def _check_core_logic_execute_rat(
    command: list[str],
    scan_root: str,
    temp_dir: str,
    xml_output_path: str,
) -> tuple[checkdata.Rat | None, str | None]:
    """Execute Apache RAT and process its output."""
    log.info(f"Executing Apache RAT from directory: {scan_root}")

    try:
        # Run the actual RAT command
        # We do check=False because we'll handle errors below
        # The timeout is five minutes
        process = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
            cwd=scan_root,
        )

        if process.returncode != 0:
            log.error(f"Apache RAT failed with return code {process.returncode}")
            log.error(f"STDOUT: {process.stdout}")
            log.error(f"STDERR: {process.stderr}")
            return checkdata.Rat(
                message=f"Apache RAT process failed with code {process.returncode}",
                errors=[
                    f"Process error code: {process.returncode}",
                    f"STDOUT: {process.stdout}",
                    f"STDERR: {process.stderr}",
                ],
            ), None

        log.info(f"Apache RAT completed successfully with return code {process.returncode}")
        log.info(f"stdout: {process.stdout[:200]}...")
    except subprocess.TimeoutExpired as e:
        log.error(f"Apache RAT process timed out: {e}")
        return checkdata.Rat(
            message="Apache RAT process timed out",
            errors=[f"Timeout: {e}"],
        ), None
    except (OSError, subprocess.SubprocessError) as e:
        log.error(f"Exception running Apache RAT: {e}")
        return checkdata.Rat(
            message=f"Apache RAT process failed: {e}",
            errors=[f"Process error: {e}"],
        ), None

    # Check that the output file exists
    if not os.path.exists(xml_output_path):
        log.error(f"XML output file not found at: {xml_output_path}")
        # List files in the temporary directory
        log.info(f"Files in {temp_dir}: {os.listdir(temp_dir)}")
        # Look in the current directory too
        log.info(f"Files in {scan_root}: {os.listdir(scan_root)}")
        return checkdata.Rat(
            message=f"RAT output XML file not found: {xml_output_path}",
            errors=[f"Missing output file: {xml_output_path}"],
        ), None

    # The XML was found correctly
    log.info(f"Found XML output at: {xml_output_path} (size: {os.path.getsize(xml_output_path)} bytes)")
    return None, xml_output_path


def _count_files_outside_directory(temp_dir: str, scan_root: str) -> int:
    """Count regular files that exist outside the scan_root directory."""
    count = 0
    scan_root_rel = os.path.relpath(scan_root, temp_dir)
    if scan_root_rel == ".":
        scan_root_rel = ""

    for root, _dirs, files in os.walk(temp_dir):
        rel_root = os.path.relpath(root, temp_dir)
        if rel_root == ".":
            rel_root = ""

        if _is_inside_directory(rel_root, scan_root_rel):
            continue

        # for filename in files:
        #     if not filename.startswith("."):
        #         count += 1
        count += len(files)

    return count


def _get_command_and_xml_output_path(
    scratch_dir: str, excludes_file_path: str | None, apply_extended_std: bool, scan_root: str, rat_jar_path: str
) -> tuple[list[str], str]:
    xml_output_path = os.path.join(scratch_dir, _RAT_REPORT_FILENAME)
    log.info(f"XML output will be written to: {xml_output_path}")

    # Convert exclusion file path to scan_root relative if inside the tree, else absolute
    excludes_file: str | None = None
    if excludes_file_path is not None:
        if not (os.path.exists(excludes_file_path) and os.path.isfile(excludes_file_path)):
            log.error(f"Exclusion file not found or not a regular file: {excludes_file_path}")
            raise RatError(f"Exclusion file is not a regular file: {excludes_file_path}")
        abs_excludes = os.path.abspath(excludes_file_path)
        abs_scan = os.path.abspath(scan_root)
        if abs_excludes.startswith(abs_scan + os.sep):
            excludes_file = os.path.relpath(abs_excludes, abs_scan)
        else:
            excludes_file = abs_excludes
        log.info(f"Using exclusion file: {excludes_file}")
    command = _build_rat_command(rat_jar_path, xml_output_path, excludes_file, apply_extended_std)
    log.info(f"Running Apache RAT: {' '.join(command)}")
    return command, xml_output_path


def _is_inside_directory(path: str, directory: str) -> bool:
    """Check whether path is inside directory, or is the directory itself."""
    if directory == "":
        return True
    if path == directory:
        return True
    return path.startswith(directory + os.sep)


def _sanitise_command_for_storage(command: list[str]) -> list[str]:
    """Replace absolute paths with filenames for known arguments."""
    path_args = {"-jar", "--input-exclude", "--input-exclude-file", "--output-file"}
    result: list[str] = []
    for i, arg in enumerate(command):
        if (i > 0) and (command[i - 1] in path_args) and os.path.isabs(arg):
            result.append(os.path.basename(arg))
        else:
            result.append(arg)
    return result


def _summary_message(valid: bool, unapproved_licenses: int, unknown_licenses: int) -> str:
    message = "All files have approved licenses"
    if not valid:
        message = "Found "
        if unapproved_licenses > 0:
            message += f"{util.plural(unapproved_licenses, 'file')} with unapproved licenses"
            if unknown_licenses > 0:
                message += " and "
        if unknown_licenses > 0:
            message += f"{util.plural(unknown_licenses, 'file')} with unknown licenses"
    return message


def _synchronous(
    archive_dir: str,
    policy_excludes: list[str],
    url_excludes: _UrlExcludes | None = None,
    rat_jar_path: str = _CONFIG.APACHE_RAT_JAR_PATH,
) -> checkdata.Rat:
    """Verify license headers using Apache RAT."""
    log.info(f"Verifying licenses with Apache RAT for {archive_dir}")
    log.info(f"PATH environment variable: {os.environ.get('PATH', 'PATH not found')}")

    java_check = _synchronous_check_java_installed()
    if java_check is not None:
        return java_check

    # Verify RAT JAR exists and is accessible
    rat_jar_path, jar_error = _synchronous_check_jar_exists(rat_jar_path)
    if jar_error:
        return jar_error

    with tempfile.TemporaryDirectory(prefix="rat_scratch_") as scratch_dir:
        log.info(f"Created scratch directory: {scratch_dir}")
        return _synchronous_core(archive_dir, scratch_dir, policy_excludes, url_excludes, rat_jar_path)


def _synchronous_check_jar_exists(rat_jar_path: str) -> tuple[str, checkdata.Rat | None]:
    """Verify that the Apache RAT JAR file exists and is accessible."""
    # Check that the RAT JAR exists
    if not os.path.exists(rat_jar_path):
        log.error(f"Apache RAT JAR not found at: {rat_jar_path}")
        return rat_jar_path, checkdata.Rat(
            message=f"Apache RAT JAR not found at: {rat_jar_path}",
            errors=[f"Missing JAR: {rat_jar_path}"],
        )

    log.info(f"Found Apache RAT JAR at: {rat_jar_path}")
    return rat_jar_path, None


def _synchronous_check_java_installed() -> checkdata.Rat | None:
    # Check that Java is installed
    # TODO: Run this only once, when the server starts
    try:
        java_version = subprocess.check_output(
            ["java", *_JAVA_MEMORY_ARGS, "-version"], stderr=subprocess.STDOUT, text=True
        )
        log.info(f"Java version: {java_version.splitlines()[0]}")
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        log.error(f"Java is not properly installed or not in PATH: {e}")

        # Try to get some output even if the command failed
        try:
            # Use run instead of check_output to avoid exceptions
            java_result = subprocess.run(
                ["java", *_JAVA_MEMORY_ARGS, "-version"],
                stderr=subprocess.STDOUT,
                stdout=subprocess.PIPE,
                text=True,
                check=False,
            )
            log.info(f"Java command return code: {java_result.returncode}")
            log.info(f"Java command output: {java_result.stdout or java_result.stderr}")

            # Try to find where Java might be located
            which_java = subprocess.run(["which", "java"], capture_output=True, text=True, check=False)
            which_java_result = which_java.stdout.strip() if (which_java.returncode == 0) else "not found"
            log.info(f"Result for which java: {which_java_result}")
        except Exception as inner_e:
            log.error(f"Additional error while trying to debug java: {inner_e}")

        return checkdata.Rat(
            message="Java is not properly installed or not in PATH",
            errors=[f"Java error: {e}"],
        )


def _synchronous_core(  # noqa: C901
    archive_dir: str,
    scratch_dir: str,
    policy_excludes: list[str],
    url_excludes: _UrlExcludes | None,
    rat_jar_path: str,
) -> checkdata.Rat:
    exclude_file_paths: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(archive_dir):
        for filename in filenames:
            if filename == _RAT_EXCLUDES_FILENAME:
                exclude_file_paths.append(os.path.relpath(os.path.join(dirpath, filename), archive_dir))
    log.info(f"Found {len(exclude_file_paths)} {_RAT_EXCLUDES_FILENAME} file(s): {exclude_file_paths}")

    # Validate that we found at most one exclusion file
    if len(exclude_file_paths) > 1:
        log.error(f"Multiple {_RAT_EXCLUDES_FILENAME} files found: {exclude_file_paths}")
        return checkdata.Rat(
            message=f"Multiple {_RAT_EXCLUDES_FILENAME} files not allowed (found {len(exclude_file_paths)})",
            errors=[f"Found {len(exclude_file_paths)} {_RAT_EXCLUDES_FILENAME} files"],
            structural=True,
        )

    # Narrow to single path after validation
    archive_excludes_path: str | None = exclude_file_paths[0] if exclude_file_paths else None

    if (error_result := _url_excludes_error_result(archive_excludes_path, url_excludes)) is not None:
        return error_result

    url_content = url_excludes.content if (url_excludes is not None) else None
    excludes_source, effective_excludes_path = _synchronous_core_excludes_source(
        archive_excludes_path, policy_excludes, url_content, archive_dir, scratch_dir
    )

    try:
        scan_root = _synchronous_core_scan_root(archive_excludes_path, archive_dir)
    except RatError as e:
        return checkdata.Rat(
            message=f"Failed to determine scan root: {e}",
            errors=[str(e)],
            excludes_source=excludes_source,
            structural=True,
        )

    # Execute RAT and get results or error
    # Extended std exclusions apply when there's no archive .rat-excludes
    apply_extended_std = excludes_source != "archive"
    try:
        command, xml_output_path = _get_command_and_xml_output_path(
            scratch_dir, effective_excludes_path, apply_extended_std, scan_root, rat_jar_path
        )
    except RatError as e:
        return checkdata.Rat(
            message=f"Failed to build RAT command: {e}",
            errors=[str(e)],
            structural=True,
        )
    # Confine RAT/java to the archive it scans and the RAT jar (read only), plus the scratch
    # directory it writes the report into. The plain command is kept for storage below.
    sandboxed_command = sandbox.command(
        command,
        ro_paths=[scan_root, os.path.dirname(rat_jar_path)],
        rw_paths=[scratch_dir],
    )
    error_result, xml_output_path = _check_core_logic_execute_rat(
        sandboxed_command, scan_root, scratch_dir, xml_output_path
    )
    if error_result is not None:
        return error_result

    # Parse the XML output
    log.info(f"Parsing RAT XML output: {xml_output_path}")
    # Make sure xml_output_path is not None before parsing
    if xml_output_path is None:
        raise ValueError("XML output path is None")

    result = _synchronous_core_parse_output(xml_output_path, scan_root)
    log.info(f"Successfully parsed RAT output with {util.plural(result.total_files, 'file')}")

    # The unknown_license_files and unapproved_files contain FileEntry objects
    # The path is relative to scan_root, so we prepend the scan_root relative path
    scan_root_rel = os.path.relpath(scan_root, archive_dir)
    result.directory = scan_root_rel
    if scan_root_rel != ".":
        for file in result.unknown_license_files:
            file.name = os.path.join(scan_root_rel, os.path.normpath(file.name))
        for file in result.unapproved_files:
            file.name = os.path.join(scan_root_rel, os.path.normpath(file.name))

    result.excludes_source = excludes_source
    result.extended_std_applied = apply_extended_std
    result.command = shlex.join(_sanitise_command_for_storage(command))
    return result


def _url_excludes_error_result(
    archive_excludes_path: str | None, url_excludes: _UrlExcludes | None
) -> checkdata.Rat | None:
    # An archive .rat-excludes wins, so a URL failure is only a problem without an archive. A
    # transient failure is non-structural so the check retries, an unavailable one is structural
    # so it's recorded as a concern
    if (archive_excludes_path is not None) or (url_excludes is None) or (url_excludes.error is None):
        return None
    return checkdata.Rat(
        message=f"Could not use the configured RAT excludes URL: {url_excludes.error}",
        errors=[url_excludes.error],
        excludes_source="url",
        structural=not url_excludes.transient,
    )


def _synchronous_core_excludes_source(
    archive_excludes_path: str | None,
    policy_excludes: list[str],
    url_content: bytes | None,
    archive_dir: str,
    scratch_dir: str,
) -> tuple[str, str | None]:
    # Determine excludes_source and effective excludes file. Precedence is archive, then the
    # fetched URL, then the hand-typed policy excludes, then defaults only
    excludes_source: str
    effective_excludes_path: str | None

    if archive_excludes_path is not None:
        excludes_source = "archive"
        effective_excludes_path = os.path.join(archive_dir, archive_excludes_path)
        log.info(f"Using archive {_RAT_EXCLUDES_FILENAME}: {archive_excludes_path}")
    elif url_content is not None:
        excludes_source = "url"
        url_excludes_file = os.path.join(scratch_dir, _URL_EXCLUDES_FILENAME)
        with open(url_excludes_file, "wb") as f:
            f.write(url_content)
        effective_excludes_path = url_excludes_file
        log.info(f"Using excludes fetched from URL, written to: {url_excludes_file}")
    elif policy_excludes:
        excludes_source = "policy"
        policy_excludes_file = os.path.join(scratch_dir, _POLICY_EXCLUDES_FILENAME)
        with open(policy_excludes_file, "w") as f:
            f.write("\n".join(policy_excludes))
        effective_excludes_path = policy_excludes_file
        log.info(f"Using policy excludes written to: {policy_excludes_file}")
    else:
        excludes_source = "none"
        effective_excludes_path = None
        log.info("No excludes: using defaults only")
    return excludes_source, effective_excludes_path


def _synchronous_core_parse_output(xml_file: str, base_dir: str) -> checkdata.Rat:
    """Parse the XML output from Apache RAT safely."""
    try:
        return _synchronous_core_parse_output_core(xml_file, base_dir)
    except (OSError, ElementTree.ParseError, defusedxml.DefusedXmlException) as e:
        log.error(f"Error parsing RAT output: {e}")
        return checkdata.Rat(
            message=f"Failed to parse Apache RAT output: {e!s}",
            errors=[f"XML parsing error: {e!s}"],
        )


def _synchronous_core_parse_output_core(xml_file: str, base_dir: str) -> checkdata.Rat:
    """Parse the XML output from Apache RAT."""
    tree = ElementTree.parse(xml_file)
    root = tree.getroot()
    if (root is None) or (root.tag != "rat-report") or ((version := root.find("version")) is None):
        raise ElementTree.ParseError("Expected a rat-report root element with a version element")

    total_files = 0
    approved_licenses = 0
    unapproved_licenses = 0
    unknown_licenses = 0

    unapproved_files: list[checkdata.RatFileEntry] = []
    unknown_license_files: list[checkdata.RatFileEntry] = []

    # Process each resource
    for resource in tree.findall(".//resource"):
        total_files += 1

        # Get the name attribute value
        name = resource.get("name", "")

        # Remove base_dir prefix for cleaner display
        if name.startswith(base_dir):
            name = name[len(base_dir) :]
        name = name.lstrip("/")
        if name.startswith("./"):
            name = name[2:]

        # Get license information
        license_elem = resource.find("license")

        if license_elem is None:
            resource_type = resource.get("type", "")
            if resource_type in {"NOTICE", "BINARY", "IGNORED", "ARCHIVE"}:
                approved_licenses += 1
            else:
                unknown_licenses += 1
                unknown_license_files.append(checkdata.RatFileEntry(name=name, license="Unknown license"))
        else:
            license_name = license_elem.get("name", "Unknown")

            if resource.find("license[@approval='true']") is not None:
                approved_licenses += 1
            elif license_name == "Unknown license":
                unknown_licenses += 1
                unknown_license_files.append(checkdata.RatFileEntry(name=name, license=license_name))
            else:
                unapproved_licenses += 1
                unapproved_files.append(checkdata.RatFileEntry(name=name, license=license_name))

    # Calculate overall validity
    valid = (unapproved_licenses == 0) and (unknown_licenses == 0)

    # Prepare a summary message of just the right length
    message = _summary_message(valid, unapproved_licenses, unknown_licenses)

    # We limit the number of files we report to 100
    return checkdata.Rat(
        valid=valid,
        message=message,
        total_files=total_files,
        approved_licenses=approved_licenses,
        unapproved_licenses=unapproved_licenses,
        unknown_licenses=unknown_licenses,
        unapproved_files=unapproved_files[:100],
        unknown_license_files=unknown_license_files[:100],
        version=version.get("version", ""),
    )


def _synchronous_core_scan_root(archive_excludes_path: str | None, archive_dir: str) -> str:
    # Determine scan root based on archive .rat-excludes location
    if archive_excludes_path is not None:
        scan_root = os.path.dirname(os.path.join(archive_dir, archive_excludes_path))

        # Verify that scan_root is inside archive_dir
        abs_scan_root = os.path.abspath(scan_root)
        abs_archive_dir = os.path.abspath(archive_dir)
        scan_root_is_inside = (abs_scan_root == abs_archive_dir) or abs_scan_root.startswith(abs_archive_dir + os.sep)
        if not scan_root_is_inside:
            log.error(f"Scan root {scan_root} is outside archive_dir {archive_dir}")
            raise RatError("Invalid archive structure: exclusion file path escapes extraction directory")

        log.info(f"Using {_RAT_EXCLUDES_FILENAME} directory as scan root: {scan_root}")

        untracked_count = _count_files_outside_directory(archive_dir, scan_root)
        if untracked_count > 0:
            log.error(f"Found {untracked_count} file(s) outside {_RAT_EXCLUDES_FILENAME} directory")
            raise RatError(f"Files exist outside {_RAT_EXCLUDES_FILENAME} directory ({untracked_count} found)")
    else:
        scan_root = archive_dir
        log.info(f"No archive {_RAT_EXCLUDES_FILENAME} found, using archive_dir as scan root: {scan_root}")

    return scan_root
