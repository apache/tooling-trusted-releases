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

import pathlib
import string
import unicodedata
from typing import Annotated, Any, Final

import pydantic

_ALPHANUM: Final = frozenset(string.ascii_letters + string.digits + "-")
_HEX_LOWER: Final = frozenset(string.hexdigits.lower())
_CHECKSUM_CHARS: Final = frozenset(string.ascii_lowercase + string.digits + ":")
# The length of each algorithm's digest in hexadecimal
_CHECKSUM_DIGEST_LENGTHS: Final[dict[str, int]] = {"sha1": 40, "sha256": 64, "sha512": 128}
_PROJECT_CHARS: Final = _ALPHANUM
_ASF_UID_CHARS: Final = frozenset(string.ascii_lowercase + string.digits + "-_")
_NUMERIC: Final = frozenset(string.digits)
_PATH_CHARS: Final = frozenset(string.ascii_letters + string.digits + "-._+~/()")
_OWNER_NAMESPACE_CHARS: Final = _ALPHANUM | frozenset(".")
_PACKAGE_NAME_CHARS: Final = _ALPHANUM | frozenset("._")
_VERSION_CHARS: Final = _ALPHANUM | frozenset(".+")

MAX_VERSION_LENGTH: Final[int] = 128


class SafeType:
    __slots__ = ("_value",)

    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        # default is the base set; subclasses can override this method
        return frozenset()

    def _additional_validations(self, value: str):
        pass

    def __init__(self, value: str) -> None:
        label = self.__class__.__name__
        if not value:
            raise ValueError(f"{label} cannot be empty")

        _assert_standard_safe_syntax(value)

        invalid = sorted(set(value) - self._valid_chars())
        if invalid:
            chars = ", ".join(repr(c) for c in invalid)
            raise ValueError(f"{label} {value!r} contains invalid characters: {chars}")

        self._additional_validations(value)

        self._value = value

    def __bool__(self) -> bool:
        return True

    def __fspath__(self) -> str:
        return self._value

    def __eq__(self, other: object) -> bool:
        if isinstance(other, self.__class__):
            return self._value == other._value
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._value)

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self._value!r})"

    def __str__(self) -> str:
        return self._value

    @classmethod
    def __get_pydantic_core_schema__(cls, _source_type: Any, _handler: Any) -> Any:
        import pydantic_core.core_schema as core_schema

        return core_schema.no_info_plain_validator_function(
            lambda v: cls(v) if isinstance(v, str) else v,
            serialization=core_schema.to_string_ser_schema(),
        )

    @classmethod
    def __get_pydantic_json_schema__(cls, _core_schema: Any, _handler: Any) -> dict[str, Any]:
        return {"type": "string"}


class StatePath:
    """An absolute path within the managed storage system.

    Tracks the managed root directory and ensures all derived paths remain within it.
    The initial path (from get_*_dir) is the root; paths created via / carry it forward.
    """

    __slots__ = ("_path", "_root")

    def __init__(self, path: pathlib.Path, root: pathlib.Path | None = None) -> None:
        if not path.is_absolute():
            raise ValueError("Path must be absolute")
        resolved = path.resolve()
        managed_root = (root or path).resolve()
        if not resolved.is_relative_to(managed_root):
            raise ValueError(f"Path {resolved} is not within managed root {managed_root}")
        self._path = path
        self._root = root or path

    def __fspath__(self) -> str:
        return str(self._path)

    def __str__(self) -> str:
        return str(self._path)

    def __truediv__(self, other: str | pathlib.Path | SafeType) -> StatePath:
        validated = other if isinstance(other, SafeType) else RelPath(str(other))
        return StatePath(self._path / validated, self._root)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, self.__class__):
            return self._path == other._path
        return NotImplemented

    @property
    def parent(self) -> StatePath:
        """Root-safe parent - cannot traverse outside the original root path"""
        return StatePath(self._path.parent, self._root)

    @property
    def path(self) -> pathlib.Path:
        return self._path

    @property
    def root(self) -> pathlib.Path:
        return self._root

    @property
    def name(self) -> str:
        return self._path.name

    @classmethod
    def __get_pydantic_core_schema__(cls, _source_type: Any, _handler: Any) -> Any:
        import pydantic_core.core_schema as core_schema

        def _validate(v: Any) -> Any:
            if isinstance(v, str):
                return cls(pathlib.Path(v))
            if isinstance(v, dict) and v.get("__type__") == "StatePath":
                return cls(pathlib.Path(v["path"]), pathlib.Path(v["root"]))
            return v

        def _serialize(v: Any) -> Any:
            return {"__type__": "StatePath", "path": str(v.path), "root": str(v.root)}

        return core_schema.no_info_plain_validator_function(
            _validate,
            serialization=core_schema.plain_serializer_function_ser_schema(_serialize),
        )

    @classmethod
    def __get_pydantic_json_schema__(cls, _core_schema: Any, _handler: Any) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "__type__": {"type": "string", "const": "StatePath"},
                "path": {"type": "string", "format": "path"},
                "root": {"type": "string", "format": "path"},
            },
            "required": ["__type__", "path", "root"],
        }


class Alphanumeric(SafeType):
    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        # default is the base set; subclasses can override this method
        return _ALPHANUM


class OwnerNamespace(SafeType):
    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        return _OWNER_NAMESPACE_CHARS


class PackageName(SafeType):
    """A package name on a third-party distribution platform, such as log4j-1.2-api or kafka_2.13."""

    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        return _PACKAGE_NAME_CHARS

    def _additional_validations(self, value: str) -> None:
        if value in {".", ".."}:
            raise ValueError("A package name cannot be . or ..")


class AsfUid(SafeType):
    """An ASF user ID validated to contain only lowercase letters, digits, hyphens, and underscores."""

    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        return _ASF_UID_CHARS

    def _additional_validations(self, value: str) -> None:
        if len(value) < 2:
            raise ValueError("ASF UID must be at least 3 characters")
        if value[0] not in string.ascii_lowercase:
            raise ValueError("ASF UID must start with a lowercase letter")


class Checksum(SafeType):
    """A checksum written as its algorithm, a colon and the lowercase hexadecimal digest."""

    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        return _CHECKSUM_CHARS

    @property
    def algorithm(self) -> str:
        return self._value.partition(":")[0]

    def _additional_validations(self, value: str) -> None:
        algorithm, colon, digest = value.partition(":")
        if (not colon) or (algorithm not in _CHECKSUM_DIGEST_LENGTHS):
            names = ", ".join(_CHECKSUM_DIGEST_LENGTHS)
            raise ValueError(f"A checksum must start with its algorithm and a colon. The algorithm is one of {names}")
        length = _CHECKSUM_DIGEST_LENGTHS[algorithm]
        if (len(digest) != length) or (set(digest) - _HEX_LOWER):
            raise ValueError(f"A {algorithm} checksum must be {length} hexadecimal characters after the colon")


class CommitHash(SafeType):
    """A source commit hash, validated as lowercase hexadecimal of a git-like length."""

    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        return _HEX_LOWER

    def _additional_validations(self, value: str) -> None:
        if len(value) != 40:
            raise ValueError("A commit hash must be exactly 40 hexadecimal characters")


class CommitteeKey(Alphanumeric):
    pass


class Numeric(SafeType):
    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        # default is the base set; subclasses can override this method
        return _NUMERIC


class ProjectKey(SafeType):
    """A project name that has been validated for safety."""

    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        return _PROJECT_CHARS

    def _additional_validations(self, value: str) -> None:
        if value != value.lower():
            raise ValueError("Project key must be lowercase")


class ReleaseKey(Alphanumeric):
    """A release name composed from a validated ProjectKey and VersionKey."""

    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        return _VERSION_CHARS


class RelPath(SafeType):
    """A relative file path that has been validated for safety."""

    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        return _PATH_CHARS

    def _additional_validations(self, value: str) -> None:
        posix_path = pathlib.PurePosixPath(value)
        windows_path = pathlib.PureWindowsPath(value)
        if posix_path.is_absolute() or windows_path.is_absolute():
            raise ValueError("Absolute paths are not allowed")
        if "//" in value:
            raise ValueError("Path cannot contain empty segments")
        # pathlib removes "." segments from Path.parts, so reject them before parsing.
        if "." in value.split("/"):
            raise ValueError("Path cannot contain directory traversal")
        for segment in pathlib.Path(value).parts:
            if segment in (".", ".."):
                raise ValueError("Path cannot contain directory traversal")
            if segment in (".git", ".svn"):
                raise ValueError("Path cannot contain SCM directories")
            if segment.startswith(".") and not segment.startswith(".atr") and segment != ".gitkeep":
                raise ValueError("Path cannot contain dotfiles")

    def as_path(self) -> pathlib.Path:
        """Return the validated path as a pathlib.Path."""
        return pathlib.Path(self._value)

    @classmethod
    def from_path(cls, value: pathlib.Path) -> RelPath:
        return cls(str(value))

    def append(self, path: str | pathlib.Path) -> RelPath:
        return RelPath(f"{self!s}/{path!s}")

    def prepend(self, path: str | pathlib.Path) -> RelPath:
        return RelPath(f"{path!s}/{self!s}")

    def removeprefix(self, prefix: str):
        return RelPath(self._value.removeprefix(prefix))

    def __lt__(self, other):
        if not isinstance(other, RelPath):
            return NotImplemented
        return self.as_path() < other.as_path()

    def __le__(self, other):
        if not isinstance(other, RelPath):
            return NotImplemented
        return self.as_path() <= other.as_path()

    def __gt__(self, other):
        if not isinstance(other, RelPath):
            return NotImplemented
        return self.as_path() > other.as_path()

    def __ge__(self, other):
        if not isinstance(other, RelPath):
            return NotImplemented
        return self.as_path() >= other.as_path()


class RelDirPath(RelPath):
    def _additional_validations(self, value: str) -> None:
        if value == ".":
            return
        super()._additional_validations(value)


class RevisionNumber(Numeric):
    """A revision number that has been validated for safety."""


class VersionKey(Alphanumeric):
    """A version name that has been validated for safety"""

    @classmethod
    def _valid_chars(cls) -> frozenset[str]:
        return _VERSION_CHARS

    def _additional_validations(self, value: str):
        if len(value) > MAX_VERSION_LENGTH:
            raise ValueError(f"A version should be at most {MAX_VERSION_LENGTH} characters")
        if value[0] not in _ALPHANUM:
            raise ValueError("A version should start with an alphanumeric character")
        if value[-1] not in _ALPHANUM:
            raise ValueError("A version should end with an alphanumeric character")


def _empty_to_none(v: object) -> object:
    if isinstance(v, str) and (not v):
        return None
    return v


def _lower_or_none(v: object) -> object:
    """Fold a commit hash or checksum to lowercase, treating a blank string as absent."""
    if isinstance(v, str):
        stripped = v.strip().lower()
        return stripped or None
    return v


def _strip_slashes_or_none(v: object) -> object:
    """Strip leading/trailing slashes from a path string; return None if only slashes."""
    if isinstance(v, str):
        stripped = v.strip("/")
        if not stripped:
            return None
        return stripped
    return v


type OptionalAlphanumeric = Annotated[
    Alphanumeric | None,
    pydantic.BeforeValidator(_strip_slashes_or_none),
]

type OptionalChecksum = Annotated[
    Checksum | None,
    pydantic.BeforeValidator(_lower_or_none),
]

type OptionalCommitHash = Annotated[
    CommitHash | None,
    pydantic.BeforeValidator(_lower_or_none),
]

type OptionalOwnerNamespace = Annotated[
    OwnerNamespace | None,
    pydantic.BeforeValidator(_strip_slashes_or_none),
]

type OptionalRelPath = Annotated[
    RelPath | None,
    pydantic.BeforeValidator(_strip_slashes_or_none),
]

type OptionalRevisionNumber = Annotated[
    RevisionNumber | None,
    pydantic.BeforeValidator(_empty_to_none),
]

type OptionalVersionKey = Annotated[
    VersionKey | None,
    pydantic.BeforeValidator(_empty_to_none),
]


def _assert_standard_safe_syntax(value: str) -> None:
    if unicodedata.normalize("NFC", value) != value:
        raise ValueError("Value must be NFC-normalized")

    for c in value:
        cat = unicodedata.category(c)
        if cat[0] == "C":
            raise ValueError("Value contains disallowed control/format character")

        if cat[0] == "M":
            raise ValueError("Value contains disallowed combining mark")
