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

"""Reading composition roots with their carried metadata and resolving their closure.

Two phases:

1. ``read_root`` reads a composition root (a working folder or a package folder): its workspace file or definition,
   its dependency index and, by hash, every carried folder in ``.metadata/dependencies/<package_hash>/`` that the
   indexes reach. This is the only part that touches storage; content files are never listed or read.
2. ``compute_closure`` is pure: it resolves effective paths (relative to the declaring package), groups nodes into
   installed instances (sharing), detects version, file and reserved-path conflicts, verifies carried pins offline,
   and maps every resolved file path to its owning instance(s). Commands can build modified in-memory roots (e.g. a
   planned install) and run it before writing anything.
"""

import logging
import posixpath
from dataclasses import (
    dataclass,
    field,
    replace,
)
from typing import (
    Dict,
    List,
    Optional,
    Set,
    Tuple,
)

from wrapp.datastructures.package_standard import (
    PackageStandardBomItem,
    guard_package_standard_metadata_relative_path,
)
from wrapp.std.case import (
    case_variants,
    describe_case_variants,
)
from wrapp.std.hashing import (
    check_content_hash,
    check_definition_hash,
    check_registered_metadata,
    recompute_package_hash,
)
from wrapp.std.model import (
    BOM_FILE,
    CARRIED_DIR,
    DEFINITION_FILE,
    DEPENDENCIES_FILE,
    METADATA_DIR,
    REQUIRED_METADATA_FILES,
    REVISION_FILE,
    STATUS_CONFLICT,
    STATUS_DEPENDENCY_ADDED,
    STATUS_DEPENDENCY_CHANGED,
    STATUS_DEPENDENCY_REMOVED,
    STATUS_METADATA_MISMATCH,
    STATUS_METADATA_MISSING,
    STATUS_PIN_MISMATCH,
    WORKSPACE_FILE,
    Bom,
    DependencyEntry,
    DependencyIndex,
    InstalledPackage,
    PackageDefinition,
    PackagePin,
    RevisionFile,
    StatusItem,
    WorkspaceFile,
    carried_folder_relative_path,
    is_excluded_from_content,
    parse_definition,
    parse_model,
)
from wrapp.utils.storage import (
    Result,
    wrapp_list_directory,
    wrapp_list_directory_supported,
    wrapp_read_file_content,
)
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
    is_folder,
    join_url_path,
)

logger = logging.getLogger("omni.wrapp")


# ---------------------------------------------------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------------------------------------------------


def join_relative(base: str, path: str) -> str:
    """Join two POSIX paths relative to the composition root, ``""`` meaning the root itself."""
    if not base:
        return path
    if not path:
        return base
    return f"{base}/{path}"


def effective_path(parent_effective_path: str, install_path: str) -> str:
    """Effective path of a dependency installed at ``install_path`` relative to its declaring package at
    ``parent_effective_path``.

    Normalized; ``""`` for the composition root. FailedCommand if the result escapes the composition root.
    """
    joined = join_relative(parent_effective_path, install_path)
    if not joined:
        return ""
    normalized = posixpath.normpath(joined)
    if normalized == ".":
        return ""
    if normalized == ".." or normalized.startswith("../") or normalized.startswith("/"):
        raise FailedCommand(f"Install path '{install_path}' relative to '{parent_effective_path or '.'}' escapes the composition root")
    return normalized


def _relative_path(parent_effective_path: str, install_path: str) -> str:
    """Like :func:`effective_path`, but a result outside the root (starting with ``..``) is kept."""
    normalized = posixpath.normpath(join_relative(parent_effective_path, install_path) or ".")
    return "" if normalized == "." else normalized


def definition_url(folder_url: str) -> str:
    """URL of the definition file in a package root folder."""
    return join_url_path(folder_url, DEFINITION_FILE)


def metadata_url(folder_url: str, relative_path: str = "") -> str:
    """URL of ``.metadata/`` (or a file inside it) in a root folder."""
    if relative_path:
        return join_url_path(folder_url, METADATA_DIR, *relative_path.split("/"))
    return join_url_path(folder_url, METADATA_DIR)


def carried_folder_url(root_url: str, package_hash: str) -> str:
    """URL of the carried folder of the package with ``package_hash`` below a root folder."""
    return join_url_path(root_url, METADATA_DIR, CARRIED_DIR, package_hash)


async def read_optional_file(url: str) -> Optional[bytes]:
    """Read a file, returning None when it does not exist (StorageOperationError on other failures)."""
    status, content = await wrapp_read_file_content(url)
    if status == Result.OK:
        return content
    if status in (Result.ERROR_NOT_FOUND, Result.ERROR_WRONG_TYPE):
        return None
    raise StorageOperationError(f"Can't read {url}: {status}", status)


# ---------------------------------------------------------------------------------------------------------------------
# Reading package folders and roots
# ---------------------------------------------------------------------------------------------------------------------


@dataclass
class PackageFolder:
    """A package (a folder with a definition, or a carried copy of one) as read from storage.

    ``location`` is the folder's path relative to the composition root (``""`` for a package root, e.g.
    ``.metadata/dependencies/<hash>`` for a carried folder). ``registered_files`` maps registered metadata names to
    their bytes (None when missing). ``unregistered_index`` is set when the folder has an index file that its
    ``metadata[]`` does not register; such an index is ignored (``index`` is None). ``revision`` comes from the
    registered revision file; an unregistered one is ignored, since no hash covers it.
    """

    url: str
    location: str
    definition: PackageDefinition
    definition_bytes: bytes
    bom: Optional[Bom] = None
    bom_bytes: Optional[bytes] = None
    index: Optional[DependencyIndex] = None
    index_bytes: Optional[bytes] = None
    registered_files: Dict[str, Optional[bytes]] = field(default_factory=dict)
    unregistered_index: bool = False
    revision: Optional[str] = None

    def pin(self) -> PackagePin:
        """The pin of this package."""
        return self.definition.pin()

    def dependencies(self) -> List[DependencyEntry]:
        """Index entries (empty without an index)."""
        return list(self.index.dependencies) if self.index is not None else []


async def read_package_folder(url: str, *, location: str = "") -> Optional[PackageFolder]:
    """Read the package at ``url``; None when it has no definition.

    Reads the definition, BOM, dependency index, registered metadata files and the registered revision file. Parse errors, and
    definitions without ``package_hash``, raise FailedCommand naming the file.
    """
    def_url = definition_url(url)
    def_bytes = await read_optional_file(def_url)
    if def_bytes is None:
        return None
    definition = parse_definition(def_bytes, def_url)
    folder = PackageFolder(url=url, location=location, definition=definition, definition_bytes=def_bytes)

    bom_url = metadata_url(url, BOM_FILE)
    folder.bom_bytes = await read_optional_file(bom_url)
    if folder.bom_bytes is not None:
        folder.bom = parse_model(Bom, folder.bom_bytes, bom_url)

    index_url = metadata_url(url, DEPENDENCIES_FILE)
    index_bytes = await read_optional_file(index_url)
    revision_bytes: Optional[bytes] = None
    for name in definition.registered_metadata_names():
        if name == BOM_FILE:
            folder.registered_files[name] = folder.bom_bytes
        elif name == DEPENDENCIES_FILE:
            folder.registered_files[name] = index_bytes
        else:
            try:
                safe = guard_package_standard_metadata_relative_path(name)
            except ValueError as e:
                raise FailedCommand(f"'{def_url}' registers an unsafe metadata name: {e}") from e
            folder.registered_files[name] = await read_optional_file(metadata_url(url, safe))
            if name == REVISION_FILE:
                revision_bytes = folder.registered_files[name]
    if index_bytes is not None and DEPENDENCIES_FILE not in folder.registered_files:
        logger.warning(f"Ignoring dependency index '{index_url}': it is not registered in the package definition's metadata[]")
        folder.unregistered_index = True
        index_bytes = None
    if index_bytes is not None:
        folder.index_bytes = index_bytes
        folder.index = parse_model(DependencyIndex, index_bytes, index_url)

    if REVISION_FILE not in folder.registered_files and await read_optional_file(metadata_url(url, REVISION_FILE)) is not None:
        # Covered by no hash, so copies of one package could show different revisions.
        logger.warning(
            f"Ignoring revision file '{metadata_url(url, REVISION_FILE)}': it is not registered in the package definition's metadata[]"
        )
    if revision_bytes is not None:
        try:
            folder.revision = parse_model(RevisionFile, revision_bytes, metadata_url(url, REVISION_FILE)).revision
        except FailedCommand as e:
            logger.warning(f"Ignoring revision of '{definition.package_id}': {e}")
    return folder


@dataclass
class Root:
    """A composition root: a working folder (``workspace`` set) or a package folder (``package`` set).

    ``index`` is the working folder's editable dependency index, or the package's registered one. ``store`` maps
    every ``package_hash`` the indexes (and a working folder's base package) reach to its carried folder, None when
    the folder is missing. ``unreachable`` lists carried folders nothing reaches; they are ignored.
    """

    url: str
    workspace: Optional[WorkspaceFile] = None
    workspace_bytes: Optional[bytes] = None
    package: Optional[PackageFolder] = None
    index: Optional[DependencyIndex] = None
    index_bytes: Optional[bytes] = None
    store: Dict[str, Optional[PackageFolder]] = field(default_factory=dict)
    unreachable: List[str] = field(default_factory=list)

    @property
    def is_working_folder(self) -> bool:
        """True for a working folder."""
        return self.workspace is not None

    @property
    def base_pin(self) -> Optional[PackagePin]:
        """The working folder's base package, if any."""
        if self.workspace is None or self.workspace.base_package is None:
            return None
        return self.workspace.base_package.to_pin()

    @property
    def base(self) -> Optional[PackageFolder]:
        """The carried folder of the working folder's base package, if any."""
        pin = self.base_pin
        return self.store.get(pin.package_hash) if pin is not None else None

    @property
    def label(self) -> str:
        """A name for messages: the package id, or the working folder's base or default id, or its URL."""
        if self.package is not None:
            return self.package.definition.package_id
        if self.base_pin is not None:
            return self.base_pin.package_id
        if self.workspace is not None and self.workspace.package_id:
            return self.workspace.package_id
        return self.url

    def dependencies(self) -> List[DependencyEntry]:
        """Direct dependencies (empty without an index)."""
        return list(self.index.dependencies) if self.index is not None else []


def dependency_changes(
    current: List[DependencyEntry], base: List[DependencyEntry]
) -> List[Tuple[str, Optional[DependencyEntry], Optional[DependencyEntry]]]:
    """Differences of the direct dependencies ``current`` against ``base``, by ``(package_id, install path)``:
    (``dependency_added``, entry, None), (``dependency_removed``, None, old entry) or (``dependency_changed``, entry,
    old entry) for another ``package_hash``. Order, ``publish_location`` and unknown fields don't count. Sorted by
    install path and ``package_id``."""
    old = {e.key: e for e in base}
    new = {e.key: e for e in current}
    changes: List[Tuple[str, Optional[DependencyEntry], Optional[DependencyEntry]]] = []
    for key in sorted(set(old) | set(new), key=lambda k: (k[1], k[0])):
        if key not in old:
            changes.append((STATUS_DEPENDENCY_ADDED, new[key], None))
        elif key not in new:
            changes.append((STATUS_DEPENDENCY_REMOVED, None, old[key]))
        elif new[key].package_hash_hex != old[key].package_hash_hex:
            changes.append((STATUS_DEPENDENCY_CHANGED, new[key], old[key]))
    return changes


async def read_workspace_file(url: str) -> Tuple[Optional[WorkspaceFile], Optional[bytes]]:
    """The workspace file of a working folder, or (None, None)."""
    ws_url = metadata_url(url, WORKSPACE_FILE)
    data = await read_optional_file(ws_url)
    if data is None:
        return None, None
    return parse_model(WorkspaceFile, data, ws_url), data


async def read_root(url: str) -> Optional[Root]:
    """Read the composition root at ``url``: a working folder, else a package folder; None when it is neither."""
    workspace, workspace_bytes = await read_workspace_file(url)
    if workspace is not None:
        root = Root(url=url, workspace=workspace, workspace_bytes=workspace_bytes)
        index_url = metadata_url(url, DEPENDENCIES_FILE)
        root.index_bytes = await read_optional_file(index_url)
        if root.index_bytes is not None:
            root.index = parse_model(DependencyIndex, root.index_bytes, index_url)
    else:
        package = await read_package_folder(url)
        if package is None:
            return None
        root = Root(url=url, package=package, index=package.index, index_bytes=package.index_bytes)
    await read_store(root)
    return root


async def read_store(root: Root) -> None:
    """Read every carried folder the root's indexes (and its base package) reach, by hash, into ``root.store``."""
    pending: List[str] = [e.package_hash_hex for e in root.dependencies()]
    if root.base_pin is not None:
        pending.append(root.base_pin.package_hash)
    while pending:
        package_hash = pending.pop()
        if package_hash in root.store:
            continue
        folder = await read_package_folder(carried_folder_url(root.url, package_hash), location=carried_folder_relative_path(package_hash))
        root.store[package_hash] = folder
        if folder is not None:
            pending.extend(e.package_hash_hex for e in folder.dependencies())
    root.unreachable = await _find_unreachable(root)
    for name in root.unreachable:
        logger.warning(f"Ignoring carried folder '{carried_folder_relative_path(name)}' below '{root.url}': nothing references it")


async def _find_unreachable(root: Root) -> List[str]:
    carried_root = join_url_path(root.url, METADATA_DIR, CARRIED_DIR)
    if not wrapp_list_directory_supported(carried_root):
        return []
    found: List[str] = []
    try:
        async for item in wrapp_list_directory(carried_root):
            name = item.relative_path.replace("\\", "/").rstrip("/").split("/")[-1]
            if is_folder(item) and name not in root.store:
                found.append(name)
    except StorageOperationError as e:
        if e.result in (Result.ERROR_NOT_FOUND, Result.ERROR_WRONG_TYPE):
            return []
        raise
    except FileNotFoundError:
        return []
    return sorted(found)


# ---------------------------------------------------------------------------------------------------------------------
# Closure
# ---------------------------------------------------------------------------------------------------------------------


@dataclass
class ClosureNode:
    """One occurrence of a package in the dependency graph (several nodes may be one shared instance).

    ``parents`` are the ``package_id`` values of the declaring packages, outermost first. ``folder`` is the carried
    folder (the package itself for a package root; None when missing), ``entry`` the declaring index entry (None for
    a package root).
    """

    effective_path: str
    pin: PackagePin
    parents: Tuple[str, ...]
    folder: Optional[PackageFolder]
    entry: Optional[DependencyEntry]


@dataclass
class Instance:
    """An installed instance: all nodes with the same effective path and ``package_hash``."""

    effective_path: str
    pin: PackagePin
    nodes: List[ClosureNode]

    @property
    def key(self) -> Tuple[str, str]:
        """(effective_path, package_hash)."""
        return (self.effective_path, self.pin.package_hash)

    @property
    def folder(self) -> Optional[PackageFolder]:
        """The carried folder of this instance, if present."""
        for node in self.nodes:
            if node.folder is not None:
                return node.folder
        return None

    @property
    def bom(self) -> Optional[Bom]:
        """The instance's BOM, if its carried metadata has one."""
        folder = self.folder
        return folder.bom if folder is not None else None

    def resolved_path(self, relative_path: str) -> str:
        """Path relative to the composition root of a BOM path of this instance."""
        return join_relative(self.effective_path, relative_path)


@dataclass
class FileOwner:
    """An instance listing a resolved file, with its BOM item."""

    instance: Instance
    item: PackageStandardBomItem

    @property
    def sha256(self) -> str:
        """SHA-256 hex of the item."""
        return (self.item.hash or {})["sha256"]


@dataclass
class Conflict:
    """A conflict found while resolving: ``kind`` is ``version``, ``file``, ``reserved_path`` or ``case``."""

    kind: str
    path: str
    message: str
    package_ids: List[str]

    def to_status_item(self) -> StatusItem:
        """As a ``conflict`` status item."""
        return StatusItem(
            kind=STATUS_CONFLICT, path=self.path, package_id=self.package_ids[0] if self.package_ids else None, message=self.message
        )


@dataclass
class Closure:
    """The resolved closure of a composition root.

    ``problems`` make the tree dirty (or a package invalid); ``warnings`` are ``metadata_missing`` findings for
    registered metadata files missing from packages accepted as incomplete.
    """

    root: Root
    nodes: List[ClosureNode]
    instances: List[Instance]
    files: Dict[str, List[FileOwner]]
    conflicts: List[Conflict]
    problems: List[StatusItem]
    warnings: List[StatusItem] = field(default_factory=list)

    @property
    def root_url(self) -> str:
        """URL of the composition root."""
        return self.root.url

    @property
    def is_working_folder(self) -> bool:
        """True when the composition root is a working folder."""
        return self.root.is_working_folder

    @property
    def has_conflicts(self) -> bool:
        """True when any version, file, reserved-path or case conflict was found."""
        return bool(self.conflicts)

    def conflict_items(self) -> List[StatusItem]:
        """Conflicts as status items."""
        return [c.to_status_item() for c in self.conflicts]

    def revision_of(self, instance: Instance) -> Optional[str]:
        """The instance's revision: from its revision file, else derived (working folder), else None."""
        folder = instance.folder
        if folder is not None and folder.revision is not None:
            return folder.revision
        workspace = self.root.workspace
        if workspace is not None and workspace.derived_revisions:
            return workspace.derived_revisions.get(instance.pin.package_hash)
        return None

    def installed_packages(self) -> List[InstalledPackage]:
        """One entry per installed instance, ordered by effective path."""
        result = [
            InstalledPackage(effective_path=i.effective_path, pin=i.pin, parents=i.nodes[0].parents, revision=self.revision_of(i))
            for i in self.instances
        ]
        return sorted(result, key=lambda p: (p.effective_path, p.pin.package_id, p.pin.package_hash))

    def owners(self, path: str) -> List[FileOwner]:
        """Instances listing ``path`` (relative to the composition root)."""
        return self.files.get(path, [])

    def expected_files(self) -> Dict[str, str]:
        """Resolved file path -> expected SHA-256 (the first owner's; conflicting paths are in ``conflicts``)."""
        return {path: owners[0].sha256 for path, owners in self.files.items()}

    def all_pins(self) -> List[PackagePin]:
        """The distinct pins of the closure (without a package root itself)."""
        seen: Dict[str, PackagePin] = {}
        for node in self.nodes:
            if node.entry is not None:
                seen.setdefault(node.pin.package_hash, node.pin)
        return list(seen.values())


def compute_closure(root: Root, *, standalone: bool = False, allow_incomplete: bool = False) -> Closure:
    """Resolve the closure of an in-memory root (pure, no storage access).

    For a package root, the package itself is the instance at ``""``; a working folder's own content (its base
    package's files) belongs to no instance. Offline verification problems (``pin_mismatch``/``metadata_mismatch``)
    are collected in ``problems``; conflicts in ``conflicts``. FailedCommand when an effective path escapes the
    composition root, unless ``standalone``: a package verified where it is stored is not an installed tree, and its
    dependencies declared next to it (``../``) resolve to paths starting with ``..``.

    Registered metadata files other than the BOM and the dependency index that are missing are ``metadata_missing``
    warnings instead of problems for every package when ``allow_incomplete``, and for the packages a working folder's
    workspace file records as incomplete (SDD "Incomplete packages").
    """
    nodes: List[ClosureNode] = []
    problems: List[StatusItem] = []
    warnings: List[StatusItem] = []
    verified: Set[Tuple[str, str]] = set()
    accepted = root.workspace.incomplete_hashes() if root.workspace is not None else set()

    def verify(folder: PackageFolder, expected: Optional[PackagePin]) -> None:
        key = (expected.package_id if expected else "", folder.location)
        if key in verified:
            return
        verified.add(key)
        tolerate = allow_incomplete or folder.definition.package_hash_hex in accepted
        found = _verify_package_folder(folder, expected, allow_incomplete=tolerate)
        problems.extend(i for i in found if i.kind != STATUS_METADATA_MISSING)
        warnings.extend(i for i in found if i.kind == STATUS_METADATA_MISSING)

    if root.package is not None:
        nodes.append(ClosureNode(effective_path="", pin=root.package.pin(), parents=(), folder=root.package, entry=None))
        verify(root.package, None)
    if root.base_pin is not None:
        base = root.base
        if base is None:
            problems.append(
                StatusItem(
                    kind=STATUS_PIN_MISMATCH,
                    path=carried_folder_relative_path(root.base_pin.package_hash),
                    package_id=root.base_pin.package_id,
                    message=f"carried folder of the base package '{root.base_pin.package_id}' is missing",
                )
            )
        else:
            verify(base, root.base_pin)

    walked: Set[Tuple[str, str]] = set()

    def walk(entries: List[DependencyEntry], location: str, parents: Tuple[str, ...]) -> None:
        for entry in entries:
            child_path = (
                _relative_path(location, entry.resolved_install_path)
                if standalone
                else effective_path(location, entry.resolved_install_path)
            )
            pin = entry.to_pin()
            carried = root.store.get(pin.package_hash)
            nodes.append(ClosureNode(effective_path=child_path, pin=pin, parents=parents, folder=carried, entry=entry))
            if carried is None:
                problems.append(
                    StatusItem(
                        kind=STATUS_PIN_MISMATCH,
                        path=carried_folder_relative_path(pin.package_hash),
                        package_id=pin.package_id,
                        message=f"carried folder of dependency '{pin.package_id}' ({pin.package_hash}) is missing",
                    )
                )
                continue
            verify(carried, pin)
            if (child_path, pin.package_hash) in walked:
                continue
            walked.add((child_path, pin.package_hash))
            walk(carried.dependencies(), child_path, parents + (pin.package_id,))

    walk(root.dependencies(), "", ())

    instances = _group_instances(nodes)
    conflicts = _version_conflicts(instances)
    files, file_conflicts = _map_files(instances)
    conflicts.extend(file_conflicts)
    conflicts.extend(_case_conflicts(instances, root))
    return Closure(root=root, nodes=nodes, instances=instances, files=files, conflicts=conflicts, problems=problems, warnings=warnings)


async def load_closure(root_url: str, *, stored_package: bool = False, allow_incomplete: bool = False) -> Closure:
    """Read the composition root at ``root_url`` with its carried metadata and resolve its closure.

    With ``stored_package``, a package root is resolved as a package where it is stored (``standalone`` in
    :func:`compute_closure`); a working folder never is. ``allow_incomplete`` is passed on.

    FailedCommand when ``root_url`` is neither a working folder nor a package folder.
    """
    root = await read_root(root_url)
    if root is None:
        raise FailedCommand(
            f"'{root_url}' is neither a working folder ('{METADATA_DIR}/{WORKSPACE_FILE}') nor a package ('{DEFINITION_FILE}')"
        )
    return compute_closure(root, standalone=stored_package and root.package is not None, allow_incomplete=allow_incomplete)


def check_closure(closure: Closure, label: str) -> None:
    """Refuse (FailedCommand naming ``label``) carried pins that don't verify offline and closure conflicts."""
    if closure.problems:
        details = "; ".join(f"{p.path}: {p.message}" for p in closure.problems)
        raise FailedCommand(f"Carried dependency metadata of '{label}' does not verify: {details}")
    if closure.conflicts:
        details = "; ".join(c.message for c in closure.conflicts)
        raise FailedCommand(f"The dependencies of '{label}' conflict: {details}")


def with_index(root: Root, index: DependencyIndex, extra_store: Optional[Dict[str, Optional[PackageFolder]]] = None) -> Root:
    """A copy of ``root`` with another index and more carried folders (in memory only)."""
    store = dict(root.store)
    store.update(extra_store or {})
    return replace(root, index=index, index_bytes=index.to_json_bytes(), store=store)


def missing_optional_metadata(folder: PackageFolder) -> List[str]:
    """Registered metadata files of ``folder`` that are missing and that an incomplete package may lack (all but the
    BOM and the dependency index)."""
    return sorted(name for name, data in folder.registered_files.items() if data is None and name not in REQUIRED_METADATA_FILES)


def _verify_package_folder(folder: PackageFolder, expected: Optional[PackagePin], *, allow_incomplete: bool = False) -> List[StatusItem]:
    """Offline verification of a package folder, against the declaring pin when given. With ``allow_incomplete``,
    missing registered metadata files other than the BOM and the dependency index are ``metadata_missing`` items."""
    definition = folder.definition
    items: List[StatusItem] = []
    where = folder.location or DEFINITION_FILE
    package_id = definition.package_id

    if expected is not None:
        if definition.package_id != expected.package_id:
            items.append(
                StatusItem(
                    kind=STATUS_PIN_MISMATCH,
                    path=where,
                    package_id=expected.package_id,
                    message=f"carried definition has package_id '{definition.package_id}', but the pin is '{expected.package_id}'",
                )
            )
        recomputed = recompute_package_hash(definition)
        if recomputed != expected.package_hash:
            items.append(
                StatusItem(
                    kind=STATUS_PIN_MISMATCH,
                    path=where,
                    package_id=expected.package_id,
                    message=f"carried definition of '{expected.package_id}' hashes to {recomputed}, but the pin is {expected.package_hash}",
                )
            )
        elif definition.package_hash_hex != recomputed:
            items.append(
                StatusItem(
                    kind=STATUS_PIN_MISMATCH,
                    path=where,
                    package_id=expected.package_id,
                    message=f"carried definition of '{expected.package_id}' records package_hash {definition.package_hash_hex}, "
                    f"but its fields hash to {recomputed}",
                )
            )
    else:
        message = check_definition_hash(definition)
        if message is not None:
            items.append(StatusItem(kind=STATUS_PIN_MISMATCH, path=where, package_id=package_id, message=message))

    tolerated = set(missing_optional_metadata(folder)) if allow_incomplete else set()
    for name, message in check_registered_metadata(definition, folder.registered_files):
        if name in tolerated:
            items.append(
                StatusItem(
                    kind=STATUS_METADATA_MISSING,
                    path=join_relative(folder.location, f"{METADATA_DIR}/{name}"),
                    package_id=package_id,
                    message=f"{message} (accepted: incomplete packages are allowed)",
                )
            )
            continue
        items.append(
            StatusItem(
                kind=STATUS_METADATA_MISMATCH,
                path=join_relative(folder.location, f"{METADATA_DIR}/{name}"),
                package_id=package_id,
                message=message,
            )
        )

    if folder.bom is None:
        if BOM_FILE not in folder.registered_files:
            items.append(
                StatusItem(
                    kind=STATUS_METADATA_MISMATCH,
                    path=join_relative(folder.location, f"{METADATA_DIR}/{BOM_FILE}"),
                    package_id=package_id,
                    message=f"'{package_id}' has no BOM",
                )
            )
    else:
        message = check_content_hash(definition, folder.bom)
        if message is not None:
            items.append(
                StatusItem(
                    kind=STATUS_METADATA_MISMATCH,
                    path=join_relative(folder.location, f"{METADATA_DIR}/{BOM_FILE}"),
                    package_id=package_id,
                    message=message,
                )
            )

    if folder.unregistered_index:
        items.append(
            StatusItem(
                kind=STATUS_METADATA_MISMATCH,
                path=join_relative(folder.location, f"{METADATA_DIR}/{DEPENDENCIES_FILE}"),
                package_id=package_id,
                message=f"dependency index of '{package_id}' is not registered in its metadata[] and is ignored",
            )
        )
    return items


def _group_instances(nodes: List[ClosureNode]) -> List[Instance]:
    by_key: Dict[Tuple[str, str], Instance] = {}
    for node in nodes:
        key = (node.effective_path, node.pin.package_hash)
        if key in by_key:
            by_key[key].nodes.append(node)
        else:
            by_key[key] = Instance(effective_path=node.effective_path, pin=node.pin, nodes=[node])
    return list(by_key.values())


def _describe_chain(node: ClosureNode) -> str:
    return " > ".join(node.parents + (node.pin.package_id,))


def _version_conflicts(instances: List[Instance]) -> List[Conflict]:
    groups: Dict[Tuple[str, str], List[Instance]] = {}
    for instance in instances:
        groups.setdefault((instance.effective_path, instance.pin.package_id), []).append(instance)
    conflicts: List[Conflict] = []
    for (path, package_id), group in groups.items():
        if len(group) < 2:
            continue
        described = ", ".join(f"{i.pin.package_hash[:12]} via {_describe_chain(i.nodes[0])}" for i in group)
        conflicts.append(
            Conflict(
                kind="version",
                path=path,
                message=f"version conflict for package '{package_id}' at '{path or '.'}': {described}",
                package_ids=[package_id],
            )
        )
    return conflicts


def _case_conflicts(instances: List[Instance], root: Root) -> List[Conflict]:
    """Package ids that differ only in case in one closure: they must not occur in one working folder (SDD)."""
    paths: Dict[str, str] = {}
    if root.base_pin is not None:
        paths[root.base_pin.package_id] = ""
    for instance in instances:
        paths.setdefault(instance.pin.package_id, instance.effective_path)
    return [
        Conflict(
            kind="case",
            path=paths[group[0]],
            message=f"package ids that differ only in case can't share one working folder: {describe_case_variants([group])}",
            package_ids=group,
        )
        for group in case_variants(paths)
    ]


def _map_files(instances: List[Instance]) -> Tuple[Dict[str, List[FileOwner]], List[Conflict]]:
    files: Dict[str, List[FileOwner]] = {}
    conflicts: List[Conflict] = []
    for instance in instances:
        bom = instance.bom
        if bom is None:
            continue
        for item in bom.items:
            resolved = instance.resolved_path(item.relative_path)
            if is_excluded_from_content(resolved):
                conflicts.append(
                    Conflict(
                        kind="reserved_path",
                        path=resolved,
                        message=f"'{instance.pin.package_id}' installs '{resolved}', a definition file or inside '{METADATA_DIR}/'",
                        package_ids=[instance.pin.package_id],
                    )
                )
                continue
            files.setdefault(resolved, []).append(FileOwner(instance=instance, item=item))
    for path, owners in files.items():
        hashes = {o.sha256 for o in owners}
        if len(hashes) > 1:
            described = ", ".join(f"{o.instance.pin.package_id} ({o.sha256[:12]})" for o in owners)
            conflicts.append(
                Conflict(
                    kind="file",
                    path=path,
                    message=f"file conflict at '{path}': {described}",
                    package_ids=sorted({o.instance.pin.package_id for o in owners}),
                )
            )
    return files, conflicts


# ---------------------------------------------------------------------------------------------------------------------
# Carried copies
# ---------------------------------------------------------------------------------------------------------------------


def snapshot_files(folder: PackageFolder) -> Dict[str, bytes]:
    """The verified files of a package folder that a carried copy holds, relative to the folder: the definition, the
    BOM, the dependency index and the registered metadata files. Never anything below ``.metadata/dependencies/``."""
    files: Dict[str, bytes] = {DEFINITION_FILE: folder.definition_bytes}
    if folder.bom_bytes is not None:
        files[f"{METADATA_DIR}/{BOM_FILE}"] = folder.bom_bytes
    if folder.index_bytes is not None:
        files[f"{METADATA_DIR}/{DEPENDENCIES_FILE}"] = folder.index_bytes
    for name, data in folder.registered_files.items():
        if data is not None:
            files[f"{METADATA_DIR}/{name}"] = data
    return files


def is_carried_store_path(relative_to_metadata: str) -> bool:
    """True for paths (relative to a ``.metadata/`` folder) inside its carried store ``dependencies/``."""
    return relative_to_metadata == CARRIED_DIR or relative_to_metadata.startswith(CARRIED_DIR + "/")
