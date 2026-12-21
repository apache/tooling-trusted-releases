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

"""Convert an Apache RAT .rat-excludes file into ATR lightweight-check exclusions, or into REUSE.toml.

RAT and the lightweight license header check read exclusion patterns differently:

* RAT patterns are Ant-style globs that resolve against the directory holding .rat-excludes, so
  "dist" or "dev/*" match only at that level, and excluding a directory excludes everything in it.
* Lightweight patterns use .gitignore syntax and match "/<archive filename>/<path in archive>",
  where the path includes the archive's top-level directory. A pattern without "/**" matches only
  that exact path, never the files inside it.

So each RAT pattern becomes two lightweight patterns, both anchored at the archive and directory
that hold .rat-excludes: the path itself and "<path>/**" for everything under it.

With --format reuse, the same paths become one REUSE.toml annotation instead (REUSE specification
3.3). REUSE.toml paths resolve against the directory holding REUSE.toml, where "*" does not cross
"/" and "**" does, so they need no archive anchor. A REUSE annotation declares a license and
copyright for files rather than excluding them, so the output is a starting point for discussion,
not an equivalent of the RAT excludes.

This module uses only the standard library, so it can also be copied and run on its own:

    python3 rat_excludes_lightweight.py apache-example-1.0-src.tar.gz
"""

import argparse
import dataclasses
import json
import os
import posixpath
import sys
import tarfile
import zipfile
from collections.abc import Iterable, Sequence
from typing import Final, Literal, TextIO

FILENAME: Final[str] = ".rat-excludes"

# The largest .rat-excludes file we read; it is a short list of patterns
MAX_BYTES: Final[int] = 64 * 1024

# Line prefixes Apache RAT treats as comments (ExclusionUtils.COMMENT_PREFIXES). RAT's list also
# has "##" and "/**", which these prefixes already cover
_COMMENT_PREFIXES: Final[tuple[str, ...]] = ("#", "//", "/*")

_ANT_PREFIX: Final[str] = "%ant["
_REGEX_PREFIX: Final[str] = "%regex["

REUSE_DEFAULT_COPYRIGHT: Final[str] = "The Apache Software Foundation"
REUSE_DEFAULT_LICENSE: Final[str] = "Apache-2.0"

type Target = Literal["lightweight", "reuse"]

_DESCRIPTION: Final[str] = (
    "Convert an Apache RAT .rat-excludes file into exclusions for the ATR lightweight license "
    "header check. Patterns are printed to standard output, one per line, ready to paste into "
    "the project's Lightweight Exclusions setting. With --format reuse, a REUSE.toml file is "
    "printed instead. Lines that cannot be converted, and other limitations, are reported on "
    "standard error."
)

_EPILOG: Final[str] = (
    "Given a source archive, the tool finds the archive's single .rat-excludes file and anchors "
    "the patterns at that archive and directory. Given a .rat-excludes file, the patterns match "
    "any archive whose top-level directory holds it, unless --archive-name and --directory say "
    "otherwise. REUSE.toml paths are relative to the directory holding .rat-excludes, so they "
    "need no anchor. Exit status: 0 on success, 1 on an input error, 2 with --strict when a line "
    "could not be converted."
)


@dataclasses.dataclass(frozen=True)
class Conversion:
    patterns: list[str]
    findings: list[Finding]

    @property
    def broader(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.broader]

    @property
    def skipped(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.skipped]


class ConversionError(Exception):
    """The input cannot be converted at all, such as an archive with no .rat-excludes file."""


@dataclasses.dataclass(frozen=True)
class Finding:
    """A limitation that affects one line of the .rat-excludes file."""

    line_no: int
    line: str
    message: str
    # True when the line produced no pattern
    skipped: bool
    # True when the line was converted, but the result can match more files than RAT does
    broader: bool = False

    @property
    def level(self) -> str:
        return "warning" if (self.skipped or self.broader) else "note"


@dataclasses.dataclass(frozen=True)
class Source:
    text: str
    archive_name: str
    directory: str
    # Where the .rat-excludes file was read from, for messages
    origin: str


def anchor_for(archive_name: str, directory: str) -> str:
    """Return the lightweight path prefix for a .rat-excludes file in directory of archive_name.

    Either part may be a glob, such as "*" or "apache-example-*-src.tar.gz". An empty directory
    means the .rat-excludes file sits at the root of the archive, with no top-level directory.
    """
    if (not archive_name) or ("/" in archive_name) or ("\\" in archive_name):
        raise ConversionError(f"Archive name must be a single file name, not {archive_name!r}")
    segments = _segments(directory)
    if ".." in segments:
        raise ConversionError(f"Directory must not contain '..': {directory!r}")
    anchor = "/" + "/".join([archive_name, *segments])
    if "[" in anchor:
        # The lightweight matcher reads "[" as the start of a character class, and Python warns
        # on the escaped form, so a literal "[" cannot be matched reliably
        raise ConversionError(f"Archive name and directory must not contain '[': {anchor!r}")
    return anchor


def convert(lines: Iterable[str], anchor: str) -> Conversion:
    """Convert .rat-excludes lines into lightweight patterns anchored at anchor."""
    return _convert_lines(lines, anchor, "lightweight")


def convert_reuse(lines: Iterable[str]) -> Conversion:
    """Convert .rat-excludes lines into REUSE.toml paths, relative to the .rat-excludes directory."""
    return _convert_lines(lines, None, "reuse")


def main(argv: Sequence[str] | None = None, stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    out = sys.stdout if (stdout is None) else stdout
    err = sys.stderr if (stderr is None) else stderr
    parser = argparse.ArgumentParser(
        prog="rat_excludes_to_lightweight",
        description=_DESCRIPTION,
        epilog=_EPILOG,
    )
    parser.add_argument(
        "source",
        help="a source archive (.tar.gz, .tgz, .tar.bz2, .tar.xz, .tar or .zip) or a .rat-excludes file",
    )
    parser.add_argument(
        "--archive-name",
        help="the archive file name to anchor the patterns at; a glob such as 'apache-example-*-src.tar.gz'"
        " keeps them working across releases (default: the archive's own name, or '*' for a .rat-excludes file)",
    )
    parser.add_argument(
        "--directory",
        help="the directory inside the archive that holds .rat-excludes, such as 'apache-example-1.0'"
        " (default: where it was found in the archive, or '*' for a .rat-excludes file)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit with status 2 when any line could not be converted",
    )
    parser.add_argument(
        "--format",
        choices=["lightweight", "reuse"],
        default="lightweight",
        help="lightweight: patterns for the Lightweight Exclusions setting (default);"
        " reuse: a REUSE.toml file with one annotation covering the same paths",
    )
    parser.add_argument(
        "--reuse-license",
        default=REUSE_DEFAULT_LICENSE,
        help=f"with --format reuse, the SPDX license expression to declare (default: {REUSE_DEFAULT_LICENSE})",
    )
    parser.add_argument(
        "--reuse-copyright",
        default=REUSE_DEFAULT_COPYRIGHT,
        help=f"with --format reuse, the copyright holder to declare (default: {REUSE_DEFAULT_COPYRIGHT})",
    )
    args = parser.parse_args(argv)

    try:
        source = read_source(args.source)
        if args.format == "reuse":
            _check_reuse_args(args)
            anchor = None
        else:
            archive_name = source.archive_name if (args.archive_name is None) else args.archive_name
            directory = source.directory if (args.directory is None) else args.directory
            anchor = anchor_for(archive_name, directory)
    except ConversionError as exc:
        print(f"error: {exc}", file=err)
        return 1

    if anchor is None:
        conversion = convert_reuse(source.text.splitlines())
        print(reuse_toml(conversion, args.reuse_license, args.reuse_copyright), end="", file=out)
        report_reuse(conversion, source, args.reuse_license, args.reuse_copyright, err)
    else:
        conversion = convert(source.text.splitlines(), anchor)
        for pattern in conversion.patterns:
            print(pattern, file=out)
        report(conversion, source.origin, anchor, err)
    if args.strict and conversion.skipped:
        return 2
    return 0


def read_source(path: str) -> Source:
    """Read the .rat-excludes text from an archive, or from a plain .rat-excludes file."""
    try:
        if tarfile.is_tarfile(path):
            return _read_tar(path)
        if zipfile.is_zipfile(path):
            return _read_zip(path)
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError as exc:
        raise ConversionError(f"Cannot read {path}: {exc.strerror or exc}") from exc
    except (tarfile.TarError, zipfile.BadZipFile) as exc:
        raise ConversionError(f"Cannot read archive {path}: {exc}") from exc
    return Source(text=_decode(data, path), archive_name="*", directory="*", origin=path)


def report(conversion: Conversion, origin: str, anchor: str, err: TextIO) -> None:
    """Write every finding and the general limitations of lightweight patterns to err."""
    _report_findings(conversion, origin, err)

    print(f"note: patterns are anchored at {anchor}/", file=err)
    if "*" not in anchor:
        print(
            "note: the archive name and directory are written out in full; if they contain the version,"
            " rerun with --archive-name and --directory globs (such as 'apache-example-*-src.tar.gz'"
            " and 'apache-example-*') so the patterns still match the next release",
            file=err,
        )
    print(
        "note: RAT's built-in default excludes (such as version control and build directories) are not"
        " in .rat-excludes, so they are not converted; add lightweight patterns for any you rely on",
        file=err,
    )
    skipped = len(conversion.skipped)
    if skipped:
        print(
            f"warning: {skipped} {'line was' if skipped == 1 else 'lines were'} not converted;"
            " the lightweight check will still check the files they exclude in RAT",
            file=err,
        )
    print(f"note: wrote {len(conversion.patterns)} lightweight patterns", file=err)


def report_reuse(
    conversion: Conversion, source: Source, license_expression: str, copyright_holder: str, err: TextIO
) -> None:
    """Write every finding and the general limitations of a REUSE.toml conversion to err."""
    _report_findings(conversion, source.origin, err)

    print(
        "warning: REUSE.toml annotations declare licensing, they do not exclude files: every file these paths"
        f" cover is declared as {license_expression} with copyright {copyright_holder}. RAT excludes often cover"
        " third-party, generated or data files under other licenses, so check each path before using this file",
        file=err,
    )
    match source.directory:
        case "*":
            where = "next to .rat-excludes"
        case "":
            where = "at the root of the archive, next to .rat-excludes"
        case directory:
            where = f"in '{directory}/' in the archive, next to .rat-excludes"
    print(f"note: put REUSE.toml {where}; the paths are relative to it", file=err)
    print(
        "note: precedence is 'closest', so a file's own license header or .license file wins over the annotation",
        file=err,
    )
    print(
        "note: RAT's built-in default excludes are not converted; REUSE has its own fixed list of ignored"
        " files (such as LICENSES/, files ignored by version control and empty files)",
        file=err,
    )
    skipped = len(conversion.skipped)
    if skipped:
        print(
            f"warning: {skipped} {'line was' if skipped == 1 else 'lines were'} not converted;"
            " REUSE.toml does not cover the files they exclude in RAT",
            file=err,
        )
    broader = len(conversion.broader)
    if broader:
        print(
            f"warning: {broader} {'line covers' if broader == 1 else 'lines cover'} more files in REUSE.toml"
            " than RAT excludes, because of how REUSE reads '**/'",
            file=err,
        )
    print(f"note: wrote {len(conversion.patterns)} REUSE.toml paths", file=err)


def reuse_toml(conversion: Conversion, license_expression: str, copyright_holder: str) -> str:
    """Render a REUSE.toml file with one annotation covering every converted path."""
    lines = ["version = 1", ""]
    if conversion.patterns:
        lines.append("[[annotations]]")
        lines.append("path = [")
        lines.extend(f"  {_toml_string(path)}," for path in conversion.patterns)
        lines.append("]")
        lines.append('precedence = "closest"')
        lines.append(f"SPDX-FileCopyrightText = {_toml_string(copyright_holder)}")
        lines.append(f"SPDX-License-Identifier = {_toml_string(license_expression)}")
    return "\n".join(lines) + "\n"


def _check_reuse_args(args: argparse.Namespace) -> None:
    if (args.archive_name is not None) or (args.directory is not None):
        raise ConversionError("--archive-name and --directory only apply to --format lightweight")
    if not args.reuse_license.strip():
        raise ConversionError("--reuse-license must not be empty")
    if not args.reuse_copyright.strip():
        raise ConversionError("--reuse-copyright must not be empty")


def _convert_lines(lines: Iterable[str], anchor: str | None, target: Target) -> Conversion:
    patterns: list[str] = []
    findings: list[Finding] = []
    for line_no, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith(_COMMENT_PREFIXES):
            if line.startswith("/*"):
                findings.append(
                    Finding(
                        line_no,
                        line,
                        "RAT reads a line starting with '/*' as a comment, so it excludes nothing in RAT and is"
                        " not converted; if it is meant as a pattern, remove the leading '/'",
                        skipped=True,
                    )
                )
            continue
        result = _convert_pattern(line, anchor, target)
        if isinstance(result, str):
            findings.append(Finding(line_no, line, result, skipped=True))
            continue
        if result[0] == _joined(anchor, ["**"]):
            where = anchor if (anchor is not None) else "the .rat-excludes directory"
            verb = "excludes" if (target == "lightweight") else "covers"
            findings.append(Finding(line_no, line, f"This pattern {verb} every file under {where}", skipped=False))
        if (target == "reuse") and ((loose := _reuse_loose_segment(result[0].split("/"))) is not None):
            findings.append(
                Finding(
                    line_no,
                    line,
                    "REUSE.toml reads '**/' as any characters, not whole directories, so this path covers more"
                    f" files than RAT excludes: it also matches names that only end with '{loose}', such as"
                    f" 'x{loose}'; check the files it covers",
                    skipped=False,
                    broader=True,
                )
            )
        for pattern in result:
            if pattern not in patterns:
                patterns.append(pattern)
    return Conversion(patterns=patterns, findings=findings)


def _convert_pattern(pattern: str, anchor: str | None, target: Target) -> list[str] | str:
    """Return the patterns for one RAT pattern, or the reason it cannot be converted."""
    if pattern.startswith(_ANT_PREFIX) and pattern.endswith("]"):
        pattern = pattern[len(_ANT_PREFIX) : -1]
    if (reason := _unsupported(pattern, target)) is not None:
        return reason
    # RAT treats a pattern ending in "/" as that directory and everything under it
    if pattern.endswith(("/", "\\")):
        pattern += "**"
    segments: list[str] = []
    for segment in _segments(pattern):
        # Repeated "**" segments mean the same as one, such as "**/" once "**" is appended
        if (segment != "**") or (segments[-1:] != ["**"]):
            segments.append(segment)
    if ".." in segments:
        return "patterns containing '..' are not converted: they point outside the .rat-excludes directory"
    if not segments:
        return "the pattern names the .rat-excludes directory itself, which RAT does not exclude"
    path = _joined(anchor, segments)
    if segments[-1] == "**":
        return [path]
    return [path, path + "/**"]


def _decode(data: bytes, origin: str) -> str:
    if len(data) > MAX_BYTES:
        raise ConversionError(f"{origin} is larger than {MAX_BYTES} bytes, so it is not a .rat-excludes file")
    return data.decode("utf-8", errors="replace")


def _joined(anchor: str | None, segments: list[str]) -> str:
    # Lightweight patterns hang off the archive anchor; REUSE.toml paths are relative
    path = "/".join(segments)
    return path if (anchor is None) else f"{anchor}/{path}"


def _located(names: list[str], archive_path: str) -> str:
    if not names:
        raise ConversionError(f"No {FILENAME} file found in {archive_path}")
    if len(names) > 1:
        listed = ", ".join(sorted(names))
        raise ConversionError(f"Found {len(names)} {FILENAME} files in {archive_path}, and RAT allows one: {listed}")
    return names[0]


def _normalise_member(name: str) -> str:
    return "/".join(_segments(name))


def _read_tar(path: str) -> Source:
    with tarfile.open(path) as archive:
        members = {
            _normalise_member(member.name): member
            for member in archive.getmembers()
            if member.isreg() and (posixpath.basename(member.name) == FILENAME)
        }
        name = _located(list(members), path)
        member = members[name]
        if member.size > MAX_BYTES:
            raise ConversionError(f"{name} in {path} is larger than {MAX_BYTES} bytes")
        f = archive.extractfile(member)
        if f is None:
            raise ConversionError(f"Cannot read {name} from {path}")
        with f:
            data = f.read(MAX_BYTES + 1)
    return _source_in_archive(data, path, name)


def _read_zip(path: str) -> Source:
    with zipfile.ZipFile(path) as archive:
        infos = {
            _normalise_member(info.filename): info
            for info in archive.infolist()
            if (not info.is_dir()) and (posixpath.basename(info.filename) == FILENAME)
        }
        name = _located(list(infos), path)
        info = infos[name]
        if info.file_size > MAX_BYTES:
            raise ConversionError(f"{name} in {path} is larger than {MAX_BYTES} bytes")
        with archive.open(info) as f:
            data = f.read(MAX_BYTES + 1)
    return _source_in_archive(data, path, name)


def _report_findings(conversion: Conversion, origin: str, err: TextIO) -> None:
    for finding in conversion.findings:
        print(f"{finding.level}: {origin}:{finding.line_no}: {finding.line}: {finding.message}", file=err)


def _reuse_loose_segment(segments: list[str]) -> str | None:
    """Return the segment a REUSE.toml path matches more loosely than RAT does, if there is one.

    REUSE turns "**/" into ".*" and drops every "/" and "*" up to the next literal character, so
    "**/_api" matches "core_api", while in RAT "_api" must be a whole directory or file name.
    """
    for index, segment in enumerate(segments):
        if (segment != "**") and ("**" in segment):
            # RAT reads "**" inside a name as "*", but REUSE lets it cross "/"
            return segment
        if (segment != "**") or (index == len(segments) - 1):
            continue
        rest = segments[index + 1 :]
        if rest == ["*"]:
            # "**/*" covers every file either way
            continue
        if rest[0].startswith("*") and (rest[0] != "*"):
            # A wildcard at the start of the name, as in "**/*.md", already allows any characters
            continue
        return next(part for part in rest if part != "*")
    return None


def _segments(path: str) -> list[str]:
    # RAT treats "\" as a path separator, ignores "." segments, and resolves a leading "/" to the
    # directory holding .rat-excludes
    return [segment for segment in path.replace("\\", "/").split("/") if segment not in ("", ".")]


def _source_in_archive(data: bytes, archive_path: str, name: str) -> Source:
    archive_name = os.path.basename(archive_path)
    origin = f"{archive_name}:{name}"
    return Source(
        text=_decode(data, origin),
        archive_name=archive_name,
        directory=posixpath.dirname(name),
        origin=origin,
    )


def _toml_string(value: str) -> str:
    # A JSON string is a valid TOML basic string: both escape '"', '\' and control characters
    return json.dumps(value, ensure_ascii=False)


def _unsupported(pattern: str, target: Target) -> str | None:
    """Return why a RAT pattern uses syntax that has no equivalent in target, if it does."""
    if target == "lightweight":
        name = "lightweight exclusions"
        character = "["
        reason = "RAT matches '[' literally, but the lightweight check reads it as the start of a character class"
    else:
        name = "REUSE.toml paths"
        character = "?"
        reason = "RAT matches any one character with '?', but REUSE.toml paths match it literally"
    if pattern.startswith("!"):
        return (
            f"negated patterns are not converted: in RAT a negation includes files for good, which {name}"
            " cannot express"
        )
    if pattern.startswith(_REGEX_PREFIX):
        return f"%regex[...] patterns are not converted: {name} support only glob patterns"
    if character in pattern:
        return f"patterns containing '{character}' are not converted: {reason}"
    return None


if __name__ == "__main__":
    sys.exit(main())
