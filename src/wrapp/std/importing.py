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

"""Adopt bare standard content from listable storage, never as a published package pin."""

import asyncio
import json
import math
import os
import re
import shutil
import tempfile
from collections import deque
from decimal import (
    Decimal,
    InvalidOperation,
)
from pathlib import Path
from typing import (
    Any,
    Coroutine,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    TypeVar,
)

from wrapp.datastructures.command_context import (
    CommandParameters,
    SchedulerContext,
)
from wrapp.datastructures.package_standard import PackageStandardBomItem
from wrapp.std.case import check_case_only_paths
from wrapp.std.hashing import (
    content_hash_hex,
    make_bom,
    read_file_bytes,
    sha256_bytes,
)
from wrapp.std.model import (
    BASE_FILE,
    BOM_FILE,
    CARRIED_DIR,
    DEFINITION_FILE,
    DEPENDENCIES_FILE,
    METADATA_DIR,
    REVISION_FILE,
    STANDARD_FILES,
    WORKSPACE_FILE,
    Bom,
    WorkspaceFile,
    parse_model,
    validate_hash_object,
    validate_relative_file_path,
)
from wrapp.std.paths import (
    find_links,
    is_link,
    local_path,
)
from wrapp.utils.nucleus_hash import calc_package_standard_hashes_from_stream
from wrapp.utils.scheduler_task_node import SchedulerTaskGroupNode
from wrapp.utils.storage import (
    Result,
    wrapp_is_local_storage,
    wrapp_list_directory,
    wrapp_list_directory_supported,
    wrapp_materialize,
    wrapp_stat,
    wrapp_url_is_folder,
)
from wrapp.utils.storage_interface import ResourceAddress
from wrapp.utils.task_throttler import CPUThrottler
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
    is_folder,
    join_url_path,
    native_io_path,
)

_CONTENT_METADATA_NAME = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_@+-]+){2,}\.json$")
_VERSION = re.compile(r"^1\.[0-9]+$")
_T = TypeVar("_T")


def import_source_url(source_url: str) -> str:
    """Storage owns address syntax and version selection; keep native paths and URL roots intact."""
    if not isinstance(source_url, str) or not source_url:
        raise FailedCommand("Import source must name a listable storage folder")
    return source_url


def import_target_path(workspace_url: str) -> Path:
    if not isinstance(workspace_url, str) or not workspace_url:
        raise FailedCommand("Import destination must name a new or empty local working folder")
    path = local_path(workspace_url)
    if path is None:
        raise FailedCommand("Import destination must be a local working folder")
    target = Path(os.path.abspath(path))
    check_empty_target(target)
    return target


def check_empty_target(target: Path) -> None:
    if is_link(str(target)) or (os.path.lexists(target) and (not target.is_dir() or any(target.iterdir()))):
        raise FailedCommand(f"Import destination '{target}' must be a new or empty local folder; existing files are never overwritten")


def check_local_source_overlap(source: str, target: Path) -> None:
    """Compare resolved spelling and physical directory identities, including aliases of source descendants."""
    if target.resolve().is_relative_to(Path(source).resolve()):
        raise FailedCommand("Import destination must not overlap or be inside the source folder")
    ancestors: set[Tuple[int, int]] = set()
    for ancestor in (target, *target.parents):
        try:
            if ancestor.exists() and os.path.samefile(source, ancestor):
                raise FailedCommand("Import destination must not overlap or be inside the source folder")
            info = os.stat(native_io_path(str(ancestor)))
            ancestors.add((info.st_dev, info.st_ino))
        except OSError:
            # Missing/unreadable sources are diagnosed by the normal backend source checks below.
            continue
    pending = [native_io_path(source)]
    seen: set[Tuple[int, int]] = set()
    while pending:
        directory = pending.pop()
        try:
            info = os.stat(directory)
            identity = (info.st_dev, info.st_ino)
            if identity in ancestors:
                raise FailedCommand("Import destination must not overlap or be inside the source folder")
            if identity in seen:
                continue  # Bind aliases can revisit a directory, including through a cycle.
            seen.add(identity)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False) and not is_link(entry.path):
                        pending.append(entry.path)
        except OSError:
            # Normal source listing below still diagnoses inaccessible or non-directory sources.
            continue


def _finite_json_number(token: str) -> float:
    value = float(token)
    try:
        preserved = math.isfinite(value) and Decimal(token) == Decimal(str(value))
    except InvalidOperation:
        preserved = False
    if not preserved:
        raise ValueError(f"JSON number '{token}' cannot be represented without changing its value")
    return value


def json_object(data: bytes, source: str) -> Dict[str, Any]:
    try:
        value = json.loads(data.decode("utf-8"), parse_float=_finite_json_number, parse_constant=_finite_json_number)
    except (UnicodeDecodeError, ValueError) as exc:
        raise FailedCommand(f"Invalid JSON in '{source}': {exc}") from exc
    if not isinstance(value, dict):
        raise FailedCommand(f"'{source}' must contain a JSON object")
    return value


def content_metadata_name(name: str) -> None:
    if name in STANDARD_FILES or not _CONTENT_METADATA_NAME.fullmatch(name):
        raise FailedCommand(f"Imported metadata '{name}' must have a reverse-domain JSON file name")


def content_metadata(name: str, data: bytes) -> None:
    """Validate only ordinary root content metadata, including non-NVIDIA reverse-domain names."""
    content_metadata_name(name)
    value = json_object(data, name)
    if not isinstance(value.get("format_version"), str) or _VERSION.fullmatch(value["format_version"]) is None:
        raise FailedCommand(f"Imported metadata '{name}' needs a supported format_version (1.minor)")


def _native_source_path(url: str) -> Optional[str]:
    """Native guards apply only when storage routing actually assigns this source to the local backend."""
    path = local_path(url)
    return path if path is not None and wrapp_is_local_storage(url) else None


def _metadata_folder(folder: str) -> None:
    if folder in STANDARD_FILES or folder == CARRIED_DIR:
        raise FailedCommand(f"Invalid imported metadata folder '{folder}': reserved standard metadata name")


def _post_creation(name: str) -> bool:
    return ".conformance." in name or name.endswith(("_validation.json", "_evaluation.json"))


async def _source_files(source_url: str, *, task_node: Optional[SchedulerTaskGroupNode] = None, jobs: int = 1) -> Dict[str, str]:
    files: Dict[str, str] = {}
    seen: set[str] = set()
    native = _native_source_path(source_url)
    if native is not None and is_link(native):
        raise FailedCommand(f"Import source '{source_url}' is a symbolic link or junction")
    links = await find_links(source_url) if native is not None else []
    if links:
        raise FailedCommand(f"Import source contains symbolic links or junctions: {', '.join(link.path for link in links)}")
    frontier = deque([(source_url, "")])

    async def list_one(url: str, prefix: str) -> None:
        async for entry in wrapp_list_directory(url):
            name = entry.relative_path.rstrip("/")
            try:
                validate_relative_file_path(name)
                if "/" in name:
                    raise ValueError("directory listing entries must name one child")
            except ValueError as exc:
                raise FailedCommand(f"Unsafe import source entry '{name}': {exc}") from exc
            relative = f"{prefix}/{name}" if prefix else name
            if relative in seen:
                raise FailedCommand(f"Import source lists duplicate path '{relative}'")
            seen.add(relative)
            child = join_url_path(url, name)
            native_child = _native_source_path(child)
            if native_child is not None and is_link(native_child):
                raise FailedCommand(f"Import source contains a symbolic link or junction: '{relative}'")
            if is_folder(entry):
                if relative == f"{METADATA_DIR}/{CARRIED_DIR}":
                    raise FailedCommand("Import of dependency/carried metadata is not supported; use std install for pinned packages")
                if prefix == METADATA_DIR:
                    _metadata_folder(name)
                frontier.append((child, relative))
            else:
                if not entry.is_regular_file:
                    raise FailedCommand(f"Import source '{relative}' is not a regular file")
                files[relative] = child

    while frontier:
        # Submit at most jobs directory tasks, rather than a recursive task per directory.
        batch = [frontier.popleft() for _ in range(min(jobs, len(frontier)))]
        if task_node is None:
            for url, prefix in batch:
                await list_one(url, prefix)
        else:
            async with task_node.create_task_group_node("List source folders") as group:
                tasks = [group.create_task(list_one(url, prefix), name=prefix or source_url) for url, prefix in batch]
            for task in tasks:
                task.result()  # TaskGroup ignores child-only cancellation; import must propagate it.
    return files


async def _finish_operation(task_node: SchedulerTaskGroupNode, description: str, operation: Coroutine[Any, Any, _T]) -> _T:
    """Drain executor-backed storage/hash work before cancellation releases its staging files.

    Cancelling asyncio.to_thread/wrap_future does not stop a running native copy or hash. Keep that operation's
    scheduled task shielded until it finishes, including repeated parent cancellation, then propagate cancellation.
    Direct scheduler shutdown skips this operation task, cancelling its owner instead so the owner can drain it.
    """
    async with task_node.create_task_group_node(description) as operation_node:
        task = operation_node.create_task(operation, name=description, cancel_on_shutdown=False)
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        return result


def _hash_staged_file(path: Path) -> Tuple[Dict[str, str], int]:
    with open(path, "rb") as stream:
        return calc_package_standard_hashes_from_stream(stream)


def _copy_leased_file(source_path: str, target: Path) -> None:
    """Copy bounded chunks to a known native staging path, without routing that path as a storage address."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(source_path, "rb") as source, open(target, "xb") as destination:
        shutil.copyfileobj(source, destination, length=1024 * 1024)


async def _copy_to_stage(source_url: str, target: Path) -> None:
    # Only source routing is allowed: a Storage API service may legitimately claim any file: prefix.
    # Materialization keeps backend throttling/caching and reserves temporary capacity before download.
    async with wrapp_materialize(ResourceAddress(source_url)) as lease:
        await CPUThrottler.me().process_local_task_multi_threaded(None, _copy_leased_file, lease.local_path(), target)


async def _copy_import_file(
    relative: str,
    source_url: str,
    stage: Path,
    *,
    payload: bool,
    dry_run: bool,
    items: List[PackageStandardBomItem],
    task_node: SchedulerTaskGroupNode,
) -> None:
    target = Path(native_io_path(str(stage.joinpath(*relative.split("/")))))
    await _finish_operation(task_node, f"Copy {relative}", _copy_to_stage(source_url, target))
    if payload:
        observed: List[Tuple[Dict[str, str], int]] = []
        await _finish_operation(
            task_node,
            f"Hash {relative}",
            CPUThrottler.me().process_local_task_multi_threaded(observed.append, _hash_staged_file, target),
        )
        hashes, size = observed[0]
        items.append(PackageStandardBomItem(relative_path=relative, size=size, hash=hashes))
    if dry_run:
        target.unlink()


def _seed_workspace(data: bytes, source_url: str) -> Tuple[WorkspaceFile, Dict[str, Any]]:
    seed = json_object(data, join_url_path(source_url, DEFINITION_FILE))
    if not isinstance(seed.get("format_version"), str) or _VERSION.fullmatch(seed["format_version"]) is None:
        raise FailedCommand("Import definition needs a supported format_version (1.minor)")
    try:
        workspace = WorkspaceFile(package_id=seed.get("package_id"), license=seed.get("license"), import_source=source_url)
        if workspace.package_id is None or workspace.license is None:
            raise ValueError("package_id and license are required")
        for name in ("content_hash", "package_hash"):
            if name in seed:
                validate_hash_object(seed[name], name)
    except ValueError as exc:
        raise FailedCommand(f"Invalid import definition: {exc}") from exc
    if "package_hash" in seed:
        raise FailedCommand("Source already declares a package_hash; use std install or std mirror for published packages")
    if not isinstance(seed.get("metadata", []), list):
        raise FailedCommand("Import definition metadata must be an array")
    extras = {
        key: value
        for key, value in seed.items()
        if key not in ("format_version", "package_id", "license", "content_hash", "package_hash", "metadata")
    }
    workspace.imported_definition = extras or None
    return workspace, seed


async def _read_import(
    source_url: str,
    files: Dict[str, str],
    stage: Path,
    task_node: SchedulerTaskGroupNode,
    *,
    file_jobs: int,
    dry_run: bool,
) -> WorkspaceFile:
    definition_url = files.get(DEFINITION_FILE)
    if definition_url is None:
        raise FailedCommand(f"Import source '{source_url}' has no '{DEFINITION_FILE}'")
    workspace, seed = _seed_workspace(await read_file_bytes(definition_url), source_url)
    registered: Dict[str, Dict[str, str]] = {}
    for entry in seed.get("metadata", []):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise FailedCommand("Import definition has an invalid metadata entry")
        name = entry["name"]
        try:
            validate_relative_file_path(name, "metadata name")
            declared_hash = entry.get("hash")
            if not isinstance(declared_hash, dict):
                raise ValueError(f"metadata '{name}' hash must be an object")
            validate_hash_object(declared_hash, f"metadata '{name}' hash")
        except ValueError as exc:
            raise FailedCommand(f"Invalid import metadata entry: {exc}") from exc
        if "/" in name or name in registered:
            raise FailedCommand(f"Import metadata entry '{name}' must name one unique root metadata file")
        registered[name] = entry["hash"]
    missing = sorted(name for name in registered if f"{METADATA_DIR}/{name}" not in files)
    if missing:
        raise FailedCommand(f"Import source is missing registered metadata: {', '.join(missing)}")

    items: List[PackageStandardBomItem] = []
    bom = None
    metadata_names: List[str] = []
    metadata_folders: set[str] = set()
    streamed: List[Tuple[str, str, bool]] = []
    for relative, url in sorted(files.items()):
        if relative == DEFINITION_FILE:
            continue
        if not relative.startswith(METADATA_DIR + "/") and (relative.endswith("/" + DEFINITION_FILE) or relative.endswith(".wrapp")):
            raise FailedCommand(f"Import of nested packages or legacy WRAPP content is not supported: '{relative}'")
        if relative.startswith(METADATA_DIR + "/"):
            name = relative[len(METADATA_DIR) + 1 :]
            if "/" in name:
                metadata_folders.add(name.split("/", 1)[0])
                streamed.append((relative, url, False))
                continue
            # Only root JSON control documents are parsed in memory; opaque folder data streams below.
            data = await read_file_bytes(url)
            if name in registered and sha256_bytes(data) != registered[name]["sha256"]:
                raise FailedCommand(f"Imported metadata '{name}' does not match its registered hash")
            if name in (DEPENDENCIES_FILE, WORKSPACE_FILE):
                raise FailedCommand(f"Import of dependency/workspace metadata is not supported: '{name}'")
            if name == BOM_FILE:
                bom = parse_model(Bom, data, url)
            elif name not in (BASE_FILE, REVISION_FILE) and not _post_creation(name):
                content_metadata(name, data)
                metadata_names.append(name)
                if not dry_run:
                    target = stage / METADATA_DIR / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
        else:
            if METADATA_DIR in relative.split("/"):
                raise FailedCommand(f"Import of nested package metadata is not supported: '{relative}'")
            streamed.append((relative, url, True))
    for offset in range(0, len(streamed), file_jobs):
        # Batches bound active transfer/hash jobs before submission. Backend transfer throttlers are acquired
        # only by materialization, never held around the operation here (which could deadlock).
        async with task_node.create_task_group_node("Import files") as group:
            tasks = []
            for relative, url, payload in streamed[offset : offset + file_jobs]:
                tasks.append(
                    group.create_task(
                        _copy_import_file(relative, url, stage, payload=payload, dry_run=dry_run, items=items, task_node=group),
                        name=relative,
                    )
                )
        for task in tasks:
            task.result()  # A cancelled child cannot silently publish an incomplete bare seed.
    actual = make_bom(items)
    if bom is not None:
        expected = {item.relative_path: item for item in bom.items}
        if len(expected) != len(bom.items) or set(expected) != {item.relative_path for item in actual.items}:
            raise FailedCommand("Imported BOM does not list exactly the source payload")
        for item in actual.items:
            declared = expected[item.relative_path]
            declared_hash = declared.hash or {}
            try:
                validate_hash_object(declared_hash, f"BOM '{item.relative_path}' hash")
            except ValueError as exc:
                raise FailedCommand(f"Invalid imported BOM: {exc}") from exc
            supported = dict(item.hash or {})
            supported.setdefault("sha256-first1m", supported["sha256"])
            if declared.size != item.size or any(
                supported[key] != value for key, value in declared_hash.items() if key in ("sha256", "sha256-first1m")
            ):
                raise FailedCommand(f"Imported BOM does not match payload '{item.relative_path}'")
    if "content_hash" in seed and seed["content_hash"]["sha256"] != content_hash_hex(actual):
        raise FailedCommand("Imported content_hash does not match the source payload")
    workspace.imported_metadata = sorted(metadata_names) or None
    workspace.imported_metadata_folders = sorted(metadata_folders) or None
    return workspace


async def import_bare_package(source_url: str, workspace_url: str, context: CommandParameters, scheduler: SchedulerContext) -> None:
    async with scheduler.parent_task_node().create_task_group_node(f"Import {source_url}") as task_node:
        await _import_bare_package(source_url, workspace_url, context, scheduler, task_node)


async def _import_bare_package(
    source_url: str, workspace_url: str, context: CommandParameters, scheduler: SchedulerContext, task_node: SchedulerTaskGroupNode
) -> None:
    source_url = import_source_url(source_url)
    target = import_target_path(workspace_url)
    native = _native_source_path(source_url)
    if native is not None:
        if is_link(native):
            raise FailedCommand(f"Import source '{source_url}' is a symbolic link or junction")
        await CPUThrottler.me().process_local_task_multi_threaded(None, check_local_source_overlap, native, target)
    if not wrapp_list_directory_supported(source_url):
        raise FailedCommand(f"Import source '{source_url}' does not support directory listing")
    if not await wrapp_url_is_folder(source_url):
        raise FailedCommand(f"Import source folder '{source_url}' does not exist or is not a folder")
    definition_url = join_url_path(source_url, DEFINITION_FILE)
    status, definition_entry = await wrapp_stat(definition_url)
    if status in (Result.ERROR_NOT_FOUND, Result.ERROR_WRONG_TYPE):
        raise FailedCommand(f"Import source '{source_url}' has no '{DEFINITION_FILE}'")
    if status != Result.OK:
        raise StorageOperationError(f"Cannot read import definition '{definition_url}': {status}", status)
    if not definition_entry.is_regular_file:
        raise FailedCommand(f"Import definition '{definition_url}' must be a regular file")
    parameters = scheduler.get_parameters()
    files = await _source_files(source_url, task_node=task_node, jobs=parameters.jobs)
    paths = set(files) | {f"{METADATA_DIR}/{WORKSPACE_FILE}"}
    for relative in list(paths):
        parts = relative.split("/")
        paths.update("/".join(parts[:index]) for index in range(1, len(parts)))
    check_case_only_paths(str(target), paths, "Import")
    ancestor = target.parent
    while not ancestor.exists():
        ancestor = ancestor.parent
    if not ancestor.is_dir():
        raise FailedCommand(f"Import destination parent '{ancestor}' is not a folder")
    with tempfile.TemporaryDirectory(prefix=".wrapp-std-import-", dir=ancestor) as temporary:
        stage = Path(temporary) / "working"
        stage.mkdir()
        workspace = await _read_import(
            source_url,
            files,
            stage,
            task_node,
            file_jobs=min(parameters.jobs, parameters.file_transfer_jobs),
            dry_run=context.dry_run,
        )
        if context.dry_run:
            return
        metadata = stage / METADATA_DIR
        metadata.mkdir(exist_ok=True)
        (metadata / WORKSPACE_FILE).write_bytes(workspace.to_json_bytes())
        check_empty_target(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.rmdir()
        stage.rename(target)


async def pending_import_files(
    workspace: WorkspaceFile, source_url: str, *, overridden: Iterable[str] = ()
) -> Tuple[Dict[str, bytes], Dict[str, str]]:
    """The import-specific metadata handoff. Ordinary base-version metadata rules are unaffected."""
    registered: Dict[str, bytes] = {}
    unregistered: Dict[str, str] = {}
    replaced = set(overridden)
    if workspace.imported_metadata or workspace.imported_metadata_folders or workspace.imported_definition:
        if workspace.base_package is not None:
            raise FailedCommand("Imported metadata defaults cannot be combined with an existing base package")
    for name in workspace.imported_metadata or []:
        content_metadata_name(name)
        if name in replaced:
            continue  # A validated explicit replacement wins even when the imported original is missing or invalid.
        url = join_url_path(source_url, METADATA_DIR, name)
        data = await read_file_bytes(url)
        content_metadata(name, data)
        registered[name] = data
    for folder in workspace.imported_metadata_folders or []:
        try:
            validate_relative_file_path(folder)
        except ValueError as exc:
            raise FailedCommand(f"Invalid imported metadata folder '{folder}': {exc}") from exc
        if "/" in folder:
            raise FailedCommand(f"Invalid imported metadata folder '{folder}'")
        _metadata_folder(folder)
        for relative, url in (await _source_files(join_url_path(source_url, METADATA_DIR, folder))).items():
            unregistered[f"{METADATA_DIR}/{folder}/{relative}"] = url
    return registered, unregistered


async def opaque_metadata_files(package_url: str) -> Dict[str, str]:
    """All files in ordinary metadata folders, excluding carried dependency snapshots and root metadata files."""
    metadata_url = join_url_path(package_url, METADATA_DIR)
    if not await wrapp_url_is_folder(metadata_url):
        return {}
    files: Dict[str, str] = {}
    async for entry in wrapp_list_directory(metadata_url):
        name = entry.relative_path.rstrip("/")
        if not is_folder(entry) or name == CARRIED_DIR:
            continue
        try:
            validate_relative_file_path(name)
            if "/" in name:
                raise ValueError("expected one metadata folder name")
        except ValueError as exc:
            raise FailedCommand(f"Invalid published metadata folder '{name}': {exc}") from exc
        _metadata_folder(name)
        for relative, url in (await _source_files(join_url_path(metadata_url, name))).items():
            files[f"{METADATA_DIR}/{name}/{relative}"] = url
    return files
