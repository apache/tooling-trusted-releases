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

"""
Decompose dist.apache.org paths into a project subproject and version.

The layout quirks the decomposer needs - which dirs are buckets, which names remap to a
different project key, and so on - used to live here as frozensets and dicts. They're now
rows in the distrule table, loaded into a DistRules snapshot (see atr/svn/dist_rules.py)
and handed in, so an admin can tune them without a code change. This module stays a pure
decomposer with no first-party imports, so it's still cheap to unit test.
"""

import dataclasses
import re
from typing import Final, Literal

# Published releases live under this prefix in the dist repo; a commit's changed paths are relative
# to the repo root, so both the cataloguer and the KEYS reflector strip it to read the layout.
RELEASE_PREFIX: Final[str] = "release/"

# The Incubator's area holds one directory per podling, each read as that podling's own area
INCUBATOR_AREA: Final[str] = "incubator"

# What a podling puts round a product's name
_PODLING_PREFIXES: Final[tuple[str, ...]] = ("incubator-", "incubating-")
_PODLING_SUFFIX: Final[str] = "-incubating"

# A version-ish component
_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"^v?\d+(?:\.\d+)*(?:[.\-_][A-Za-z0-9]+)*$")

# A bare single digit, a major-version grouping dir (xerces/c/2) not a version
_BARE_DIGIT_RE: Final[re.Pattern[str]] = re.compile(r"^\d$")

# Splits a flat name-version; non-greedy so spark-4.1.0-preview1 comes apart at the version
_COMBINED_RE: Final[re.Pattern[str]] = re.compile(r"^(?P<name>.+?)-(?P<version>v?\d+(?:\.\d+)*(?:[.\-][A-Za-z0-9]+)*)$")

# Semver plus an optional ASF qualifier tail in a filename. A qualifier can't run straight on into
# a letter, so a classifier that just starts with one (microprofile, minimal, crlf, .crate) isn't
# read as m or cr. The check sits before the build number so beta-1a still keeps its 1
_SEMVER_FILE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![0-9])(\d+(?:\.\d+)+(?:[.\-](?:alpha|beta|rc|cr|m|milestone|preview|pre|incubating|final|ga)(?![A-Za-z])(?:[.\-]?[0-9]+)?)*)",
    re.IGNORECASE,
)

# Calver dates (2026-01-27 or 20050330), limited to 19xx/20xx
_CALVER_FILE_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2}|(?:19|20)\d{6})(?!\d)")

# A bare-integer or OSGi r-number version (commons-parent-105, felix-dependencymanager-r16), only
# when a release classifier or the extension follows it, so a stray number in a name is not read as
# a version. Tried last, so a dotted semver or a calver date always wins.
_BARE_VERSION_FILE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<=[-_])(r?\d+)"
    r"(?=[-_](?:src|source|source-release|bin|binary|native|dist|distribution|javadoc|docs?|assembly|project)\b"
    r"|\.[A-Za-z]|$)",
    re.IGNORECASE,
)

# Airflow ships its providers as flat calver batches: a dated source alongside every provider
# package, in one dir with no version subdir. These spot the batch source and the per-provider
# packages so the watcher and cataloguer can collapse them into one project keyed by calver. The
# provider *areas* (the drop dirs) are a tunable, so they live in the distrule table instead
_AIRFLOW_CALVER_SOURCE_RE: Final[re.Pattern[str]] = re.compile(
    r"^apache[-_]airflow[-_](?:backport[-_])?providers-(\d{4})[-.](\d{1,2})[-.](\d{1,2})-source\.tar\.gz$"
)
_AIRFLOW_PROVIDER_FILE_RE: Final[re.Pattern[str]] = re.compile(r"^apache[-_]airflow[-_](?:backport[-_])?providers[-_]")


@dataclasses.dataclass(frozen=True)
class Decomposed:
    subproject: str | None
    version: str | None
    source: Literal["dir", "combined", "filename", "unknown"]
    # The version as the dist path writes it (3.0.0-M3), where version is the lowercased key
    written_version: str | None = None


@dataclasses.dataclass(frozen=True)
class DistRules:
    # A snapshot of the decomposer's tunables, loaded once per operation from the distrule
    # table. Treated as read-only so a commit or a backfill pass decomposes against one consistent
    # set of rules. dist_rules.load builds it; the decomposer only ever reads it
    project_remaps: dict[tuple[str, str | None], str]
    grouping_buckets: frozenset[str]
    committee_buckets: frozenset[tuple[str, str]]
    excluded_parts: frozenset[str]
    name_build_suffixes: frozenset[str]
    airflow_provider_areas: frozenset[str]

    def airflow_provider_area(self, committee: str, parts: tuple[str, ...]) -> str | None:
        # The airflow provider area a file sits under (airflow/<area>/), or None
        if committee != "airflow":
            return None
        if parts and (parts[0] in self.airflow_provider_areas):
            return parts[0]
        return None

    def decompose(self, committee: str, parts: tuple[str, ...], filename: str | None = None) -> Decomposed | None:
        # The version key is lowercased so a case split (turbine 2.2-RC1 vs 2.2-rc1) is one release,
        # and the spelling is kept beside it for the catalogue to store. A name keeps its podling
        # dressing only where a remap is keyed on it
        decomposed = self._decompose(committee, parts, filename)
        if decomposed is None:
            return None
        if self.project_remap(committee, decomposed.subproject) is None:
            decomposed = dataclasses.replace(decomposed, subproject=product_name(committee, decomposed.subproject))
        if decomposed.version is None:
            return decomposed
        return dataclasses.replace(decomposed, version=decomposed.version.lower(), written_version=decomposed.version)

    def decompose_path(self, path: str) -> tuple[str, Decomposed, bool, str | None] | None:
        # release/<committee>/... only; returns committee, decomposition, is_dir and
        # the filename (None for a directory). A podling's directory under the Incubator is its own
        # area, so incubator/<podling>/... reads as <podling>/... and the podling is the committee
        if not path.startswith(RELEASE_PREFIX):
            return None
        is_dir = path.endswith("/")
        rel = path.removeprefix(RELEASE_PREFIX).rstrip("/")
        if not rel:
            return None
        parts = rel.split("/")
        committee = parts[0]
        rest = parts[1:]
        # A file directly under incubator/ has no podling directory to read
        if (committee == INCUBATOR_AREA) and (len(rest) > (0 if is_dir else 1)):
            committee, rest = rest[0], rest[1:]
        if not rest:
            return None
        if is_dir:
            decomposed = self.decompose(committee, tuple(rest), None)
            filename = None
        else:
            filename = rest[-1]
            decomposed = self.decompose(committee, tuple(rest[:-1]), filename)
        if decomposed is None:
            return None
        return committee, decomposed, is_dir, filename

    def project_remap(self, committee: str, subproject: str | None) -> str | None:
        # The project key a dist-path remaps to when the bare-name match can't reach it, or None.
        # Per-entry only - a blanket rule mis-hits (camel-karaf is Camel's)
        return self.project_remaps.get((committee, subproject))

    def _decompose(self, committee: str, parts: tuple[str, ...], filename: str | None) -> Decomposed | None:
        # parts are the dirs below the committee, filename the release file if any. A grouping bucket
        # aside, the subproject comes from the first dir and the version from the filename when it has
        # one (a .../4.5/ series dir covers 4.5.x; the file pins 4.5.13), with the dir as the fallback
        if any(part.lower() in self.excluded_parts for part in parts):
            # A path through a bundled-package dir (bigtop's repos/) identifies no release
            return None
        parts = _strip_self_prefix(committee, parts)
        if not parts:
            return self._filename_only(committee, filename)
        if self._is_grouping_bucket(committee, parts, filename):
            # The dirs are just a distribution bucket (airflow's providers/<series>), so the
            # subproject and version both live in the filename, as in the flat layout
            return self._filename_only(committee, filename)
        subproject, dir_version, dir_source = _subproject_and_dir_version(committee, parts)
        # A nested dir names its own project only when a remap says so - a language flavour dir under
        # a <committee>-<version> release (avro/avro-1.11.5/rust), or a second product shipped inside
        # a podling's area (incubator/seata/incubator-seata-go). Otherwise it stays flattened onto
        # the first dir's project, the way avro's cpp/java/py bindings do, so this can't split a
        # binding off from its release
        nested = self._nested_remap(committee, parts)
        if nested is not None:
            subproject = nested
        version, source = _choose_version(dir_version, dir_source, filename)
        return Decomposed(subproject=subproject, version=version, source=source)

    def _filename_only(self, committee: str, filename: str | None) -> Decomposed | None:
        # A file directly under the committee has no dir to name the subproject, so it comes from
        # the filename before the version (sling does this); a name == committee is a TLP release
        if not filename:
            return None
        version = version_from_filename(filename)
        if version is None:
            return None
        name = self._strip_name_suffixes(filename[: filename.find(version)].rstrip("-._"))
        if (not name) or (name.lower().removeprefix("apache-") == committee):
            return Decomposed(subproject=None, version=version, source="filename")
        return Decomposed(subproject=name, version=version, source="filename")

    def _is_grouping_bucket(self, committee: str, parts: tuple[str, ...], filename: str | None) -> bool:
        # A leading dir that's a bucket holds a project's sub-packages or builds rather than
        # naming a subproject, so the subproject and version come from the filename. The
        # subproject may be null (a flat TLP release like myfaces/source/myfaces-1.0.9-src.tgz)
        # or named (airflow/providers/apache_airflow_providers_<name>); either way the filename
        # must carry a version, or there's nothing for the bucket to key on. A committee bucket is
        # scoped, where the name is a real subproject elsewhere (cordova ships platform repos under
        # platforms/ and its tooling under tools/, so the name comes from the file, not the bucket)
        if filename is None:
            return False
        lead = parts[0].lower()
        if (lead not in self.grouping_buckets) and ((committee, lead) not in self.committee_buckets):
            return False
        return self._filename_only(committee, filename) is not None

    def _nested_remap(self, committee: str, parts: tuple[str, ...]) -> str | None:
        # The name of a dir below the first that a remap gives its own project. The dir may carry
        # the version as well (incubator/casbin/jcasbin-2.0.0-incubating), where the remap is keyed
        # on the name alone
        for part in parts[1:]:
            if self.project_remap(committee, part) is not None:
                return part
            combined = _split_combined(part)
            if (combined is not None) and (self.project_remap(committee, combined[0]) is not None):
                return combined[0]
        return None

    def _strip_name_suffixes(self, name: str) -> str:
        # Drop trailing build/status tokens (chukwa-incubating-src -> chukwa); keep at least one
        # token so a name that is only a suffix word survives
        tokens = name.split("-")
        while (len(tokens) > 1) and (tokens[-1].lower() in self.name_build_suffixes):
            tokens.pop()
        return "-".join(tokens)


def airflow_calver_date(filename: str) -> str | None:
    # The calver date of a providers batch source, normalised to YYYY-MM-DD, or None
    match = _AIRFLOW_CALVER_SOURCE_RE.match(filename)
    if match is None:
        return None
    year, month, day = match.groups()
    return f"{year}-{int(month):02d}-{int(day):02d}"


def candidate_keys(committee: str, subproject: str | None) -> list[str]:
    # Dist layout and project keys don't always line up (commons/lang -> commons-lang, but
    # accumulo/accumulo-access is already its key), so try the obvious shapes. apache-/apache_ come
    # off and underscores become hyphens, so an underscored dist name lines up with the registry's
    # hyphenated key instead of seeding an underscore duplicate. Project keys are lowercase, so
    # the dist name is lowercased too (pekko/HTTP -> pekko-http)
    if not subproject:
        return [committee]
    lowered = subproject.lower()
    bare = lowered.removeprefix("apache-").removeprefix("apache_").replace("_", "-")
    keys: list[str] = []
    for name in dict.fromkeys([bare, lowered]):
        keys += [name, f"{committee}-{name}"]
    return keys


def is_airflow_provider_filename(filename: str) -> bool:
    # A provider package or its batch source, by name - used to skip the stray copies of these that
    # sit directly under airflow/ (duplicates of the ones under airflow/providers/)
    return _AIRFLOW_PROVIDER_FILE_RE.match(filename) is not None


def module_component(committee: str, subproject: str | None) -> str | None:
    # aries, sling and felix ship each maven module as its own release named committee.component.submodule
    # (aries.blueprint.core, sling.auth.core), so hundreds of modules would key as separate projects.
    # Return the component - the segment after the committee - to collapse them, or None when the
    # subproject isn't that shape (a plain name, or a re-published spec jar like org.osgi.core)
    if subproject is None:
        return None
    bare = subproject.removeprefix("org.apache.")
    if not bare.startswith(f"{committee}."):
        return None
    return bare[len(committee) + 1 :].split(".")[0] or None


def product_name(committee: str, subproject: str | None) -> str | None:
    # A podling dresses its names (incubator-seata-go, apache-wayang-incubating) and none of that
    # is part of the product's name. What's left may be the area's own name, which is the main
    # product and not a subproject
    if subproject is None:
        return None
    name = subproject
    for prefix in _PODLING_PREFIXES:
        if name.lower().startswith(prefix):
            name = name[len(prefix) :]
    if name.lower().endswith(_PODLING_SUFFIX):
        name = name[: -len(_PODLING_SUFFIX)]
    if (not name) or (name.lower().removeprefix("apache-") == committee):
        return None
    return name


def version_from_filename(filename: str) -> str | None:
    # Semver wins over calver so a dotted release isn't misread as a date. The semver tail keeps
    # a qualifier's build number, so alpha-1 and alpha-2 stay distinct, and a dotted classifier
    # (Xerces-J-bin.2.10.0) still parses
    semver = _SEMVER_FILE_RE.search(filename)
    if semver is not None:
        return semver.group(1)
    calver = _CALVER_FILE_RE.search(filename)
    if calver is not None:
        return calver.group(1)
    bare = _BARE_VERSION_FILE_RE.search(filename)
    if bare is not None:
        return bare.group(1)
    return None


def _choose_version(
    dir_version: str | None, dir_source: Literal["dir", "combined", "unknown"], filename: str | None
) -> tuple[str | None, Literal["dir", "combined", "filename", "unknown"]]:
    # The dir and the filename can each carry a version. An explicit version dir is the release
    # boundary, so a file under it whose own version doesn't refine the dir is a sub-component -
    # an opendal language binding at its own version, or the kafka_2.13-4.3.1 Scala build - and
    # stays on the dir's release. The filename wins only when it refines the dir (a 4.5 series dir
    # the 4.5.13 file pins, a 1.0.0-incubating tail) or there's no dir version to anchor to
    if dir_version is not None:
        dir_version = _normalise_version(dir_version)
    name_version = version_from_filename(filename) if filename else None
    if name_version is None:
        return dir_version, dir_source
    if (dir_version is not None) and not _refines(name_version, dir_version):
        return dir_version, dir_source
    return name_version, "filename"


def _is_version_dir(component: str) -> bool:
    if _BARE_DIGIT_RE.match(component):
        return False
    return bool(_VERSION_RE.match(component))


def _normalise_version(version: str) -> str:
    # A version dir sometimes uses underscores as the separator (0_92, 1_4_7); the release
    # key uses dots. Only the key changes - the real path keeps its underscores for downloads
    return version.replace("_", ".")


def _refines(candidate: str, base: str) -> bool:
    # 4.0.0-rc-7 refines a 4 series and 4.5.13 a 4.5 one; 40.1 refines neither. The candidate has
    # to continue the base at a separator, so a longer number can't pass as a prefix match
    if not candidate.startswith(base):
        return False
    tail = candidate[len(base) :]
    return (tail == "") or (tail[0] in ".-_")


def _split_combined(component: str) -> tuple[str, str] | None:
    match = _COMBINED_RE.match(component)
    if match is None:
        return None
    return match.group("name"), match.group("version")


def _strip_self_prefix(committee: str, parts: tuple[str, ...]) -> tuple[str, ...]:
    # jackrabbit/jackrabbit/... and ace/apache-ace/... are the TLP's own area, not
    # a subproject. Drop a leading dir that just repeats the committee
    if parts and (parts[0] in (committee, f"apache-{committee}")):
        return parts[1:]
    return parts


def _subproject_and_dir_version(
    committee: str, parts: tuple[str, ...]
) -> tuple[str | None, str | None, Literal["dir", "combined", "unknown"]]:
    # First dir decides the subproject; the version is whichever dir looks like one
    first = parts[0]
    if _is_version_dir(first):
        return None, first, "dir"
    combined = _split_combined(first)
    if combined is not None:
        name, version = combined
        subproject = None if name == committee else name
        # maven-4/4.0.0-rc-7: the combined dir is a major-series grouping and the version dir
        # below it is the release, so that one wins when it refines the series number. Without
        # this the whole series keys as one release called "4", and deleting a superseded RC
        # dir archives that instead of the RC
        for part in parts[1:]:
            if _is_version_dir(part) and _refines(_normalise_version(part), version):
                return subproject, part, "dir"
        return subproject, version, "combined"
    for part in parts[1:]:
        if _is_version_dir(part):
            return first, part, "dir"
        deeper = _split_combined(part)
        if deeper is not None:
            return first, deeper[1], "combined"
    return first, None, "unknown"
