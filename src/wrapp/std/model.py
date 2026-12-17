# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Data model of standard-only package dependencies.

Constants for the standard's file names, pydantic models for the files (definitions, BOM, dependency index,
workspace file, revision file, base record, index lines) and the dataclasses returned by the public ``wrapp.std``
API. All file models preserve unknown fields when read and written (PKG.DEF.001, PKG.META.001).
"""

import json
import re
from dataclasses import dataclass
from typing import (
    Any,
    Dict,
    Generic,
    List,
    Optional,
    Set,
    Tuple,
    Type,
    TypeVar,
    Union,
)

from pydantic import (
    BaseModel,
    ConfigDict,
    ValidationError,
    field_validator,
    model_validator,
)

from wrapp.datastructures.package_standard import (
    PackageStandardBomItem,
    PackageStandardMetadataEntry,
    compute_content_hash,
)
from wrapp.datastructures.patch import Patch
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.path_safety import validate_relative_file_path
from wrapp.utils.utils import FailedCommand

# ---------------------------------------------------------------------------------------------------------------------
# File names and layout
# ---------------------------------------------------------------------------------------------------------------------

FORMAT_VERSION = "1.0"
DEFINITION_FILE = "com.nvidia.simready.packaging.json"
METADATA_DIR = ".metadata"
BOM_FILE = "com.nvidia.simready.packaging.bom.json"
DEPENDENCIES_FILE = "com.nvidia.simready.packaging.dependencies.json"
REVISION_FILE = "com.nvidia.simready.packaging.revision.json"
BASE_FILE = "com.nvidia.simready.packaging.base.json"
WORKSPACE_FILE = "com.nvidia.simready.packaging.workspace.json"
CARRIED_DIR = "dependencies"  # inside METADATA_DIR: .metadata/dependencies/<package_hash>/
REPOSITORY_INDEX_FILE = "com.nvidia.simready.packaging.repository.jsonl"

MAX_PACKAGE_ID_LENGTH = 255

STATUS_MODIFIED = "modified"
STATUS_MISSING = "missing"
STATUS_PIN_MISMATCH = "pin_mismatch"
STATUS_METADATA_MISMATCH = "metadata_mismatch"
STATUS_CONFLICT = "conflict"
STATUS_CHANGED = "changed"
STATUS_ADDED = "added"
STATUS_REMOVED = "removed"
STATUS_METADATA_MISSING = "metadata_missing"
STATUS_LINK = "link"
STATUS_UNLISTED = "unlisted"
STATUS_DEPENDENCY_ADDED = "dependency_added"
STATUS_DEPENDENCY_REMOVED = "dependency_removed"
STATUS_DEPENDENCY_CHANGED = "dependency_changed"
STATUS_KINDS = (
    STATUS_MODIFIED,
    STATUS_MISSING,
    STATUS_PIN_MISMATCH,
    STATUS_METADATA_MISMATCH,
    STATUS_CONFLICT,
    STATUS_CHANGED,
    STATUS_ADDED,
    STATUS_REMOVED,
    STATUS_METADATA_MISSING,
    STATUS_LINK,
    STATUS_UNLISTED,
    STATUS_DEPENDENCY_ADDED,
    STATUS_DEPENDENCY_REMOVED,
    STATUS_DEPENDENCY_CHANGED,
)
# Changes of a working folder's direct dependency index compared with its base package's.
DEPENDENCY_CHANGE_KINDS = (STATUS_DEPENDENCY_ADDED, STATUS_DEPENDENCY_REMOVED, STATUS_DEPENDENCY_CHANGED)
# Findings about the working folder's own changes compared with its base package (its own content and its direct
# dependencies); they don't make a tree dirty, and without them create would make nothing new.
OWN_CONTENT_KINDS = (STATUS_CHANGED, STATUS_ADDED, STATUS_REMOVED) + DEPENDENCY_CHANGE_KINDS
# Findings that don't make a tree dirty or a package invalid: own changes, and registered metadata files missing from
# packages accepted as incomplete (a warning).
CLEAN_KINDS = OWN_CONTENT_KINDS + (STATUS_METADATA_MISSING,)
# Registered metadata files that create writes itself; callers can't pass them as extra metadata.
STANDARD_FILES = (
    DEFINITION_FILE,
    BOM_FILE,
    DEPENDENCIES_FILE,
    REVISION_FILE,
    BASE_FILE,
    WORKSPACE_FILE,
    REPOSITORY_INDEX_FILE,
)
# Registered metadata files an incomplete package must still have: without them its content or closure is unknown.
REQUIRED_METADATA_FILES = (BOM_FILE, DEPENDENCIES_FILE)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PACKAGE_ID_FORBIDDEN_RE = re.compile(r'[<>:"/\\|?*\s\x00-\x1f\x7f-\x9f]')
_METADATA_NAME_RE = re.compile(r"^com\.nvidia\.simready\.[^.]+(?:\.[^.]+)*\.json$")


def carried_folder_relative_path(package_hash: str) -> str:
    """Path of the carried folder of the package with ``package_hash`` (SHA-256 hex), relative to a root."""
    return f"{METADATA_DIR}/{CARRIED_DIR}/{package_hash}"


@wrapp_public_api
def is_excluded_from_content(relative_path: str) -> bool:
    """True for paths that are never package content: definition files and anything inside a ``.metadata`` folder.

    Applies to paths relative to any package root or composition root.

    :param relative_path: The path, with POSIX separators (backslashes are read as separators too).
    :return: True when the path names a definition file or lies inside a ``.metadata`` folder at any depth.
    """
    parts = [p for p in relative_path.replace("\\", "/").split("/") if p]
    if not parts:
        return False
    if parts[-1] == DEFINITION_FILE:
        return True
    return METADATA_DIR in parts


# ---------------------------------------------------------------------------------------------------------------------
# Field validation helpers
# ---------------------------------------------------------------------------------------------------------------------


def validate_sha256(value: str, what: str = "sha256") -> str:
    """Validate a lowercase hex SHA-256 digest. Raises ``ValueError``."""
    if not isinstance(value, str) or not _SHA256_RE.match(value):
        raise ValueError(f"{what} must be 64 lowercase hex characters, got {value!r}")
    return value


def validate_hash_object(value: Dict[str, str], what: str = "hash") -> Dict[str, str]:
    """Validate a hash object ``{"sha256": "<hex>"}`` (other algorithms are kept). Raises ``ValueError``."""
    if not isinstance(value, dict) or "sha256" not in value:
        raise ValueError(f"{what} must be an object with a 'sha256' field, got {value!r}")
    validate_sha256(value["sha256"], f"{what}.sha256")
    return value


def validate_package_id(value: str) -> str:
    """Validate a ``package_id``: PKG.DEF.001 (non-empty, at most 255 characters, no control characters, whitespace
    or ``<>:"/\\|?*``) and, because an id can become a folder name, not ``.``/``..`` and not ending with ``.``.
    Raises ``ValueError``."""
    if not isinstance(value, str) or not value:
        raise ValueError("package_id must be a non-empty string")
    if len(value) > MAX_PACKAGE_ID_LENGTH:
        raise ValueError(f"package_id must have at most {MAX_PACKAGE_ID_LENGTH} characters, got {len(value)}")
    if _PACKAGE_ID_FORBIDDEN_RE.search(value):
        raise ValueError(f'package_id {value!r} must not contain control characters, whitespace or any of <>:"/\\|?*')
    if value in (".", "..") or value.endswith("."):
        raise ValueError(f"package_id {value!r} must not be '.' or '..' and must not end with '.'")
    return value


@wrapp_public_api
def validate_metadata_name(value: str) -> str:
    """Validate the name of a metadata file a caller registers on create: a plain file name
    ``com.nvidia.simready.<name>.json`` (no folders, no empty name parts, none of the characters a ``package_id``
    can't hold) that is not one of the standard's own files (``STANDARD_FILES``).

    :param value: The file name, as it would be given in ``MetadataFile.name``.
    :return: ``value``, when it is valid.
    :raises ValueError: When the name is not valid; the message says why.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("metadata file name must be a non-empty string")
    if len(value) > MAX_PACKAGE_ID_LENGTH:
        raise ValueError(f"metadata file name must have at most {MAX_PACKAGE_ID_LENGTH} characters, got {len(value)}")
    if _PACKAGE_ID_FORBIDDEN_RE.search(value) or not _METADATA_NAME_RE.match(value):
        raise ValueError(f"metadata file name {value!r} must be a plain file name 'com.nvidia.simready.<name>.json'")
    if value in STANDARD_FILES:
        raise ValueError(f"metadata file name {value!r} is one of the standard's own files, which create writes itself")
    return value


def validate_install_path(value: str) -> str:
    """Validate a dependency install path.

    ``""`` or a relative POSIX path: no leading or trailing ``/``, no empty or ``.`` components, no backslashes, no
    ``.metadata`` component, and ``..`` only as one leading component (a sibling of the declaring package).
    """
    if not isinstance(value, str):
        raise ValueError(f"install path must be a string, got {value!r}")
    if value == "":
        return value
    if "\\" in value:
        raise ValueError(f"install path {value!r} must not contain backslashes")
    if "\0" in value:
        raise ValueError(f"install path {value!r} must not contain NUL characters")
    if value.startswith("/") or value.endswith("/"):
        raise ValueError(f"install path {value!r} must not start or end with '/'")
    if len(value) >= 2 and value[1] == ":":
        raise ValueError(f"install path {value!r} must be relative")
    for position, component in enumerate(value.split("/")):
        if component in ("", "."):
            raise ValueError(f"install path {value!r} must not contain empty or '.' components")
        if component == ".." and position > 0:
            raise ValueError(f"install path {value!r} may contain '..' only as its first component")
        if component == METADATA_DIR:
            raise ValueError(f"install path {value!r} must not contain a '{METADATA_DIR}' component")
    if value == "..":
        raise ValueError("install path '..' must name a folder below the parent")
    return value


# ---------------------------------------------------------------------------------------------------------------------
# File models
# ---------------------------------------------------------------------------------------------------------------------


class _StdFileModel(BaseModel):
    """Base for the standard's JSON files: unknown fields are preserved."""

    model_config = ConfigDict(extra="allow")

    def to_json_bytes(self) -> bytes:
        """Serialize to UTF-8 JSON (indent 2). Optional known fields that are ``None`` are omitted; unknown fields kept."""
        return (json.dumps(self._dump_without_none(), indent=2) + "\n").encode("utf-8")

    def _dump_without_none(self) -> Dict[str, Any]:
        data = self.model_dump(mode="json")
        for field_name in type(self).model_fields:
            if data.get(field_name, 0) is None:
                del data[field_name]
        return data


def _check_license(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("license must be a non-empty string")
    return value


@wrapp_public_api
class PackageDefinition(_StdFileModel):
    """A package definition (PKG.DEF.001), the file ``DEFINITION_FILE`` at a package's root, with registered metadata
    and both hashes.

    ``metadata`` lists the registered files of ``.metadata/`` by name with their SHA-256. ``content_hash`` and
    ``package_hash`` are hash objects ``{"sha256": "<hex>"}``; ``content_hash_hex`` and ``package_hash_hex`` give the
    digests. Validation checks the fields' form only: use ``recompute_package_hash`` to check ``package_hash``
    against the fields it covers. Unknown fields are kept; ``to_json_bytes()`` writes the file's bytes.
    """

    format_version: str = FORMAT_VERSION
    package_id: str
    license: str
    metadata: List[PackageStandardMetadataEntry]
    content_hash: Dict[str, str]
    package_hash: Dict[str, str]

    @field_validator("package_id")
    @classmethod
    def _check_package_id(cls, value: str) -> str:
        return validate_package_id(value)

    @field_validator("license")
    @classmethod
    def _check_license(cls, value: str) -> str:
        return _check_license(value)

    @field_validator("content_hash")
    @classmethod
    def _check_content_hash(cls, value: Dict[str, str]) -> Dict[str, str]:
        return validate_hash_object(value, "content_hash")

    @field_validator("package_hash")
    @classmethod
    def _check_package_hash(cls, value: Dict[str, str]) -> Dict[str, str]:
        return validate_hash_object(value, "package_hash")

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, value: List[PackageStandardMetadataEntry]) -> List[PackageStandardMetadataEntry]:
        seen = set()
        for entry in value:
            validate_relative_file_path(entry.name, "metadata entry name")
            if entry.name.split("/")[0] == CARRIED_DIR:
                raise ValueError(f"metadata entry name {entry.name!r} is inside the reserved carried store '{CARRIED_DIR}/'")
            validate_hash_object(entry.hash, f"metadata entry {entry.name!r} hash")
            if entry.name in seen:
                raise ValueError(f"metadata entry {entry.name!r} is listed twice")
            seen.add(entry.name)
        return value

    @property
    def package_hash_hex(self) -> str:
        """The SHA-256 hex digest of ``package_hash``."""
        return self.package_hash["sha256"]

    @property
    def content_hash_hex(self) -> str:
        """The SHA-256 hex digest of ``content_hash``."""
        return self.content_hash["sha256"]

    def registered_metadata_names(self) -> List[str]:
        """Names of the registered metadata files (relative to ``.metadata/``)."""
        return [entry.name for entry in self.metadata]

    def pin(self) -> "PackagePin":
        """The pin of this package."""
        return PackagePin(package_id=self.package_id, package_hash=self.package_hash_hex)


@wrapp_public_api
class Bom(_StdFileModel):
    """The bill of materials (PKG.BOM.001) listing a package's own content files.

    Written like the BOM of ovpackage's package-standard sidecars (``json.dumps(..., indent=2)`` without a trailing
    newline), so both write the same bytes for the same files. Item paths must be safe relative POSIX paths.
    """

    format_version: str = FORMAT_VERSION
    items: List[PackageStandardBomItem]

    def to_json_bytes(self) -> bytes:
        """Serialize like ``wrapp.datastructures.package_standard.package_standard_model_json`` (UTF-8)."""
        return json.dumps(self._dump_without_none(), indent=2).encode("utf-8")

    @property
    def content_hash(self) -> str:
        """The SHA-256 hex ``content_hash`` of these items (PKG.HASH.001)."""
        return compute_content_hash(list(self.items))["sha256"]

    @model_validator(mode="after")
    def _check_items(self) -> "Bom":
        seen = set()
        for item in self.items:
            validate_relative_file_path(item.relative_path, "BOM item path")
            if item.relative_path in seen:
                raise ValueError(f"BOM lists {item.relative_path!r} twice")
            seen.add(item.relative_path)
            validate_hash_object(item.hash or {}, f"BOM item {item.relative_path!r} hash")
        return self


class PinObject(_StdFileModel):
    """A pin as written to standard files: ``package_id`` plus the ``package_hash`` object."""

    package_id: str
    package_hash: Dict[str, str]

    @field_validator("package_id")
    @classmethod
    def _check_package_id(cls, value: str) -> str:
        return validate_package_id(value)

    @field_validator("package_hash")
    @classmethod
    def _check_package_hash(cls, value: Dict[str, str]) -> Dict[str, str]:
        return validate_hash_object(value, "package_hash")

    @property
    def package_hash_hex(self) -> str:
        """The SHA-256 hex digest of ``package_hash``."""
        return self.package_hash["sha256"]

    def to_pin(self) -> "PackagePin":
        """As a public pin."""
        return PackagePin(package_id=self.package_id, package_hash=self.package_hash_hex)

    @classmethod
    def from_pin(cls, pin: "PackagePin") -> "PinObject":
        """From a public pin."""
        return cls(package_id=pin.package_id, package_hash=pin.package_hash_object())


class DependencyEntry(PinObject):
    """One entry of a dependency index: a pinned direct dependency installed at ``install_path``, relative to the
    location of the package that declares it (default: the ``package_id``). Unknown fields (``path`` among them) are
    kept and mean nothing to wrapp (PKG.META.003)."""

    install_path: Optional[str] = None
    publish_location: Optional[str] = None

    @field_validator("install_path")
    @classmethod
    def _check_install_path(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else validate_install_path(value)

    @property
    def resolved_install_path(self) -> str:
        """The install path: ``install_path``, or the ``package_id`` when ``install_path`` is absent."""
        return self.install_path if self.install_path is not None else self.package_id

    @property
    def key(self) -> Tuple[str, str]:
        """(``package_id``, install path): unique within an index."""
        return (self.package_id, self.resolved_install_path)


@wrapp_public_api
class DependencyIndex(_StdFileModel):
    """``.metadata/com.nvidia.simready.packaging.dependencies.json`` (``DEPENDENCIES_FILE``): the direct dependencies
    of a package or working folder.

    Each entry of ``dependencies`` pins one dependency: ``package_id``, the hash object ``package_hash``
    (``package_hash_hex`` gives the digest), an optional ``install_path`` relative to the declaring package
    (``resolved_install_path`` is ``install_path``, or the ``package_id`` when it is absent) and an optional
    ``publish_location``. A ``package_id`` is listed at most once per install path. Unknown fields of the index and of
    its entries are kept; ``to_json_bytes()`` writes the file's bytes.
    """

    format_version: str = FORMAT_VERSION
    dependencies: List[DependencyEntry] = []

    @model_validator(mode="after")
    def _check_unique_entries(self) -> "DependencyIndex":
        seen = set()
        for entry in self.dependencies:
            if entry.key in seen:
                raise ValueError(f"dependency {entry.package_id!r} at install path {entry.resolved_install_path!r} is listed twice")
            seen.add(entry.key)
        return self

    def _dump_without_none(self) -> Dict[str, Any]:
        data = super()._dump_without_none()
        data["dependencies"] = [entry._dump_without_none() for entry in self.dependencies]
        return data

    def entries_for(self, package_id: str) -> List[DependencyEntry]:
        """Entries with ``package_id``."""
        return [e for e in self.dependencies if e.package_id == package_id]


class WorkspaceFile(_StdFileModel):
    """``.metadata/com.nvidia.simready.packaging.workspace.json``: marks a working folder and records its base package.

    ``incomplete_packages`` records the packages installed with the incomplete-metadata opt-in: their missing
    registered metadata files (other than the BOM and the dependency index) are warnings, not problems.
    """

    format_version: str = FORMAT_VERSION
    base_package: Optional[PinObject] = None
    install_source: Optional[str] = None
    package_id: Optional[str] = None
    license: Optional[str] = None
    derived_revisions: Optional[Dict[str, str]] = None
    incomplete_packages: Optional[List[PinObject]] = None
    import_source: Optional[str] = None
    imported_metadata: Optional[List[str]] = None
    imported_metadata_folders: Optional[List[str]] = None
    imported_definition: Optional[Dict[str, Any]] = None

    @field_validator("package_id")
    @classmethod
    def _check_package_id(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else validate_package_id(value)

    @field_validator("license")
    @classmethod
    def _check_license(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else _check_license(value)

    def _dump_without_none(self) -> Dict[str, Any]:
        data = super()._dump_without_none()
        if self.base_package is not None:
            data["base_package"] = self.base_package._dump_without_none()
        if self.incomplete_packages is not None:
            data["incomplete_packages"] = [pin._dump_without_none() for pin in self.incomplete_packages]
        return data

    def incomplete_hashes(self) -> Set[str]:
        """The ``package_hash`` values of the packages installed with the incomplete-metadata opt-in."""
        return {pin.package_hash_hex for pin in self.incomplete_packages or []}


@wrapp_public_api
class RevisionFile(_StdFileModel):
    """``.metadata/com.nvidia.simready.packaging.revision.json``: a human-readable revision, for display only.

    ``std_create`` writes and registers it for the ``revision`` it is given. Read one with
    ``parse_model(RevisionFile, data, source)``; ``revision`` is a non-empty string. The file counts only when the
    package definition registers it in ``metadata[]``: no hash covers an unregistered one, and the ``std`` commands
    ignore it.
    """

    format_version: str = FORMAT_VERSION
    revision: str

    @field_validator("revision")
    @classmethod
    def _check_revision(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("revision must be a non-empty string")
        return value


class BaseRecord(_StdFileModel):
    """``.metadata/com.nvidia.simready.packaging.base.json``: the package a package was created from."""

    format_version: str = FORMAT_VERSION
    base_package: PinObject

    def _dump_without_none(self) -> Dict[str, Any]:
        data = super()._dump_without_none()
        data["base_package"] = self.base_package._dump_without_none()
        return data


class RepositoryIndexLine(_StdFileModel):
    """One line of an index (``com.nvidia.simready.packaging.repository.jsonl``).

    ``url`` points at a definition and must be immutable; relative URLs resolve against the index's location.
    """

    package_id: str
    package_hash: Dict[str, str]
    url: str
    revision: Optional[str] = None
    revision_derived: Optional[bool] = None
    description: Optional[str] = None
    mirror_source: Optional[str] = None

    @field_validator("package_id")
    @classmethod
    def _check_package_id(cls, value: str) -> str:
        return validate_package_id(value)

    @field_validator("package_hash")
    @classmethod
    def _check_package_hash(cls, value: Dict[str, str]) -> Dict[str, str]:
        return validate_hash_object(value, "package_hash")

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not value:
            raise ValueError("url must be non-empty")
        return value

    @property
    def package_hash_hex(self) -> str:
        """The SHA-256 hex digest of ``package_hash``."""
        return self.package_hash["sha256"]

    def to_json_line(self) -> str:
        """Compact single-line JSON without a trailing newline."""
        return json.dumps(self._dump_without_none(), separators=(",", ":"))

    def to_pin(self) -> "PackagePin":
        """The pin this line describes."""
        return PackagePin(package_id=self.package_id, package_hash=self.package_hash_hex)


# ---------------------------------------------------------------------------------------------------------------------
# Parsing helpers (raise FailedCommand naming the file)
# ---------------------------------------------------------------------------------------------------------------------

_M = TypeVar("_M", bound=BaseModel)


def _load_json_object(data: bytes, source: str) -> Dict[str, Any]:
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise FailedCommand(f"Failed to parse '{source}' as JSON: {e}") from e
    if not isinstance(obj, dict):
        raise FailedCommand(f"'{source}' must contain a JSON object")
    return obj


@wrapp_public_api
def parse_model(model_type: Type[_M], data: Union[bytes, Dict[str, Any]], source: str) -> _M:
    """Parse and validate one of the standard's JSON files.

    :param model_type: The model of the file, e.g. ``Bom`` or ``DependencyIndex``.
    :param data: The file's bytes (UTF-8 JSON), or the already decoded JSON object.
    :param source: A name for the file, such as its path or URL; error messages name it.
    :return: The validated model.
    :raises FailedCommand: When ``data`` is not a JSON object or is not valid for ``model_type``.
    """
    obj = _load_json_object(data, source) if isinstance(data, (bytes, bytearray)) else data
    try:
        return model_type.model_validate(obj)
    except ValidationError as e:
        raise FailedCommand(f"'{source}' is not a valid {model_type.__name__}: {_format_validation_error(e)}") from e


@wrapp_public_api
def parse_definition(data: bytes, source: str) -> PackageDefinition:
    """Parse and validate a package definition.

    The definition's ``package_hash`` is read as recorded; ``recompute_package_hash`` checks it against the fields
    it covers.

    :param data: The bytes of the definition file (UTF-8 JSON).
    :param source: A name for the file, such as its path or URL; error messages name it.
    :return: The validated definition.
    :raises FailedCommand: When ``data`` is not a valid definition, or has no ``package_hash``: such a package can't
        be pinned, so it can neither be installed nor depended on.
    """
    obj = _load_json_object(data, source)
    if obj.get("package_hash") is None:
        raise FailedCommand(f"'{source}' has no package_hash; only packages with a package_hash can be installed or depended on")
    return parse_model(PackageDefinition, obj, source)


def _format_validation_error(e: ValidationError) -> str:
    parts = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err.get("loc", ()))
        msg = err.get("msg", "")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts)


# ---------------------------------------------------------------------------------------------------------------------
# Public API result types
# ---------------------------------------------------------------------------------------------------------------------


@wrapp_public_api
@dataclass(frozen=True)
class PackagePin:
    """Exact reference to a standard package: ``package_id`` plus ``package_hash`` (SHA-256 hex)."""

    package_id: str
    package_hash: str

    def package_hash_object(self) -> Dict[str, str]:
        """The hash object ``{"sha256": package_hash}`` as written to standard files."""
        return {"sha256": self.package_hash}


@wrapp_public_api
@dataclass(frozen=True)
class InstalledPackage:
    """One installed instance of the resolved closure of a working folder or package.

    ``effective_path`` is relative to the composition root (``""`` for a package root itself). ``parents`` are the
    ``package_id`` values of the packages that declare it, outermost first (empty for direct entries of the root).
    ``revision`` is the package's revision when it has a revision file, else a derived one, else None.
    """

    effective_path: str
    pin: PackagePin
    parents: Tuple[str, ...]
    revision: Optional[str] = None


@wrapp_public_api
@dataclass(frozen=True)
class StatusItem:
    """A finding of ``std_status``/``std_verify``.

    ``kind`` is one of ``modified``, ``missing``, ``pin_mismatch``, ``metadata_mismatch``, ``conflict``, ``link`` (a
    symbolic link or junction) and ``unlisted`` (a file in a stored package that its BOM doesn't list), which make a
    tree dirty or a package invalid; ``changed``, ``added`` and ``removed`` for the working folder's own content,
    and ``dependency_added``, ``dependency_removed`` and ``dependency_changed`` for its direct dependencies (``path``
    is the entry's resolved install path), compared with its base package; or ``metadata_missing``, a
    warning for a registered metadata file missing from a package accepted as incomplete. ``path`` is relative to the
    composition root (a file or a carried folder).
    """

    kind: str
    path: str
    package_id: Optional[str]
    message: str


@wrapp_public_api
@dataclass(frozen=True)
class MetadataFile:
    """A metadata file to register in a package created by ``std_create``.

    ``name`` is the file name in ``.metadata/`` (``com.nvidia.simready.<name>.json``, not one of the standard's own
    files) and ``data`` its exact bytes, a JSON object.
    """

    name: str
    data: bytes


_R = TypeVar("_R")


@wrapp_public_api
@dataclass(frozen=True)
class Plan(Generic[_R]):
    """What a planning function of ``wrapp.std`` returns. Nothing was written.

    ``result`` is what the command it plans returns (``std_plan_install``: the pin ``std_install`` returns).
    ``patch`` holds the operations that make it true: copy operations for content, each naming its source file, the
    ``hashes`` and ``size`` the copy must have and the WRAPP hash where it is known; create-file operations for the
    small files the command generates; an append-file operation for a line of a repository index; delete
    operations. They are ``wrapp.PatchOpCopy``, ``wrapp.PatchOpCreateFile``, ``wrapp.PatchOpAppendFile`` and
    ``wrapp.PatchOpDelete``; ``operation_type`` tells them apart too. An empty patch means there is nothing to do.
    ``std_apply_patch`` applies the patch on WRAPP's storage backends; a caller with storage of its own applies the
    operations itself and gives the guarantees ``std_apply_patch`` documents.
    """

    result: _R
    patch: Patch
