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

"""Convert an Apache RAT .rat-excludes file into ATR lightweight-check exclusions.

RAT and the lightweight license header check read exclusion patterns differently:

* RAT patterns are Ant-style globs that resolve against the directory holding .rat-excludes, so
  "dist" or "dev/*" match only at that level, and excluding a directory excludes everything in it.
* Lightweight patterns use .gitignore syntax and match "/<archive filename>/<path in archive>",
  where the path includes the archive's top-level directory. A pattern without "/**" matches only
  that exact path, never the files inside it.

So each RAT pattern becomes two lightweight patterns, both anchored at the archive and directory
that hold .rat-excludes: the path itself and "<path>/**" for everything under it.

This module uses only the standard library, so it can also be copied and run on its own:

    python3 rat_excludes_lightweight.py apache-example-1.0-src.tar.gz
"""

import argparse
import dataclasses
import os
import posixpath
import sys
import tarfile
import zipfile
from collections.abc import Iterable, Sequence
from typing import Final, TextIO

FILENAME: Final[str] = ".rat-excludes"

# The largest .rat-excludes file we read; it is a short list of patterns
MAX_BYTES: Final[int] = 64 * 1024

# Line prefixes Apache RAT treats as comments (ExclusionUtils.COMMENT_PREFIXES). RAT's list also
# has "##" and "/**", which these prefixes already cover
_COMMENT_PREFIXES: Final[tuple[str, ...]] = ("#", "//", "/*")

_ANT_PREFIX: Final[str] = "%ant["
_REGEX_PREFIX: Final[str] = "%regex["

_DESCRIPTION: Final[str] = (
    "Convert an Apache RAT .rat-excludes file into exclusions for the ATR lightweight license "
    "header check. Patterns are printed to standard output, one per line, ready to paste into "
    "the project's Lightweight Exclusions setting. Lines that cannot be converted, and other "
    "limitations, are reported on standard error."
)

_EPILOG: Final[str] = (
    "Given a source archive, the tool finds the archive's single .rat-excludes file and anchors "
    "the patterns at that archive and directory. Given a .rat-excludes file, the patterns match "
    "any archive whose top-level directory holds it, unless --archive-name and --directory say "
    "otherwise. Exit status: 0 on success, 1 on an input error, 2 with --strict when a line "
    "could not be converted."
)


@dataclasses.dataclass(frozen=True)
class Conversion:
    patterns: list[str]
    findings: list[Finding]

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
    # True when the line produced no lightweight pattern
    skipped: bool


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
        result = _convert_pattern(line, anchor)
        if isinstance(result, str):
            findings.append(Finding(line_no, line, result, skipped=True))
            continue
        if result[0] == anchor + "/**":
            findings.append(Finding(line_no, line, f"This pattern excludes every file under {anchor}", skipped=False))
        for pattern in result:
            if pattern not in patterns:
                patterns.append(pattern)
    return Conversion(patterns=patterns, findings=findings)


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
    args = parser.parse_args(argv)

    try:
        source = read_source(args.source)
        archive_name = source.archive_name if (args.archive_name is None) else args.archive_name
        directory = source.directory if (args.directory is None) else args.directory
        anchor = anchor_for(archive_name, directory)
    except ConversionError as exc:
        print(f"error: {exc}", file=err)
        return 1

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
    """Write every finding and the general limitations to err."""
    for finding in conversion.findings:
        level = "warning" if finding.skipped else "note"
        print(f"{level}: {origin}:{finding.line_no}: {finding.line}: {finding.message}", file=err)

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


def _convert_pattern(pattern: str, anchor: str) -> list[str] | str:
    """Return the lightweight patterns for one RAT pattern, or the reason it cannot be converted."""
    if pattern.startswith(_ANT_PREFIX) and pattern.endswith("]"):
        pattern = pattern[len(_ANT_PREFIX) : -1]
    if (reason := _unsupported(pattern)) is not None:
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
    path = anchor + "/" + "/".join(segments)
    if segments[-1] == "**":
        return [path]
    return [path, path + "/**"]


def _decode(data: bytes, origin: str) -> str:
    if len(data) > MAX_BYTES:
        raise ConversionError(f"{origin} is larger than {MAX_BYTES} bytes, so it is not a .rat-excludes file")
    return data.decode("utf-8", errors="replace")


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


def _unsupported(pattern: str) -> str | None:
    """Return why a RAT pattern uses syntax that has no lightweight equivalent, if it does."""
    if pattern.startswith("!"):
        return (
            "negated patterns are not converted: in RAT a negation includes files for good, which"
            " lightweight exclusions cannot express"
        )
    if pattern.startswith(_REGEX_PREFIX):
        return "%regex[...] patterns are not converted: lightweight exclusions support only glob patterns"
    if "[" in pattern:
        return (
            "patterns containing '[' are not converted: RAT matches '[' literally, but the lightweight"
            " check reads it as the start of a character class"
        )
    return None


if __name__ == "__main__":
    sys.exit(main())
