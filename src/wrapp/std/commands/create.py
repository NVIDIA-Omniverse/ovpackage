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

"""``wrapp std create``: create a package from a working folder into a storage location, and move the working
folder forward to it."""

import asyncio
import json
import logging
from dataclasses import (
    dataclass,
    field,
)
from typing import (
    Awaitable,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
)

import typer

from wrapp.datastructures.authentication import capture_auth
from wrapp.datastructures.command_context import (
    CommandParameters,
    context_from_params,
)
from wrapp.datastructures.package_standard import PackageStandardBomItem
from wrapp.datastructures.patch import (
    ItemType,
    Patch,
    PatchOpAppendFile,
    PatchOpCopy,
    PatchOpCreateFile,
    PatchOpDelete,
)
from wrapp.options import (
    AuthOption,
    DebugLevelFlag,
    InteractiveAuthFlag,
    JsonLoggingFlag,
    LogFileOption,
    VerboseFlag,
)
from wrapp.std.case import (
    check_case_only_ids,
    check_case_only_paths,
    warn_case_only_paths,
)
from wrapp.std.closure import (
    Closure,
    PackageFolder,
    Root,
    check_closure,
    compute_closure,
    definition_url,
    dependency_changes,
    join_relative,
    metadata_url,
    read_optional_file,
    read_root,
    snapshot_files,
    with_index,
)
from wrapp.std.commands._cli import (
    run_cli,
    std_app,
)
from wrapp.std.commands.apply_patch import apply_std_patch
from wrapp.std.commands.install import (
    carried_copy_files,
    file_url,
    list_tree,
    reachable_hashes,
    relocate,
    with_incomplete,
    write_file,
)
from wrapp.std.hashing import (
    build_definition,
    check_definition_hash,
    make_bom,
    read_file_bytes,
    sha256_bytes,
    sha256_file,
)
from wrapp.std.importing import (
    opaque_metadata_files,
    pending_import_files,
)
from wrapp.std.model import (
    BASE_FILE,
    BOM_FILE,
    DEFINITION_FILE,
    DEPENDENCIES_FILE,
    METADATA_DIR,
    REPOSITORY_INDEX_FILE,
    REVISION_FILE,
    WORKSPACE_FILE,
    BaseRecord,
    Bom,
    DependencyEntry,
    DependencyIndex,
    MetadataFile,
    PackageDefinition,
    PackagePin,
    PinObject,
    Plan,
    RevisionFile,
    WorkspaceFile,
    carried_folder_relative_path,
    is_excluded_from_content,
    parse_definition,
    validate_install_path,
    validate_metadata_name,
    validate_package_id,
    validate_relative_file_path,
)
from wrapp.std.paths import (
    ExcludePatterns,
    Link,
    describe_paths,
    find_links,
    links_that_count,
)
from wrapp.std.repository import (
    RepositoryIndexLine,
    closure_folder_hashes,
    find_by_hash,
    index_folder_url,
    index_line_bytes,
    index_url_for,
    is_hf_repository,
    make_index_line,
    package_definition_relative_url,
    package_relative_location,
    parse_repository_index,
    resolve_line_folder,
)
from wrapp.std.transfer import (
    ContentDigest,
    digest_file,
    digest_files,
)
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.logging import log_args
from wrapp.utils.storage import (
    Result,
    wrapp_list_directory,
    wrapp_url_is_folder,
)
from wrapp.utils.storage_interface import ListEntry
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
    is_folder,
    join_url_path,
)
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd

logger = logging.getLogger("omni.wrapp")

T = TypeVar("T")


@std_app.command(name="create")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_create_command(
    source: str = typer.Argument(..., help="Folder URL of the working folder"),
    target: str = typer.Argument(..., help="Storage location (folder or hf://datasets/... URL) whose index receives the package"),
    package_id: Optional[str] = typer.Option(
        None, "--package-id", help="package_id (default: the working folder's, else its base package's)"
    ),
    license: Optional[str] = typer.Option(None, "--license", help="License (default: the working folder's, else its base package's)"),
    revision: Optional[str] = typer.Option(None, "--revision", help="Human-readable revision, for display"),
    metadata: Optional[List[str]] = typer.Option(
        None, "--metadata", help="JSON file to register in .metadata/ under its file name (com.nvidia.simready.<name>.json); repeatable"
    ),
    exclude: Optional[List[str]] = typer.Option(
        None, "--exclude", help="Glob (relative to the root; ** spans folders) of files that are not package content; repeatable"
    ),
    closure_folder: Optional[List[str]] = typer.Option(
        None, "--closure-folder", help="Package folder of a dependency that need not be in TARGET's index; repeatable"
    ),
    no_index: bool = typer.Option(False, "--no-index", help="Don't append the package's line to TARGET's index"),
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    Create a package from the working folder SOURCE into TARGET.
    """
    context, _ = context_from_params()

    async def _create_from_cli() -> PackagePin:
        files = [MetadataFile(name=_file_name(url), data=await read_file_bytes(url)) for url in metadata or []]
        return await std_create(
            source,
            target,
            package_id=package_id,
            license=license,
            revision=revision,
            metadata=files if metadata else None,
            exclude=exclude,
            closure_folders=closure_folder or None,
            write_index=not no_index,
            context=context,
        )

    pin = await run_cli(f"std create '{source}'", context, _create_from_cli())
    print("\t".join([pin.package_id, pin.package_hash]))


def _file_name(url: str) -> str:
    """The last path component of a file URL or path."""
    return url.replace("\\", "/").rstrip("/").split("/")[-1]


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_create(
    source_url: str,
    target_url: str,
    *,
    package_id: Optional[str] = None,
    license: Optional[str] = None,
    revision: Optional[str] = None,
    metadata: Optional[Sequence[MetadataFile]] = None,
    exclude: Optional[Sequence[str]] = None,
    closure_folders: Optional[Sequence[str]] = None,
    write_index: bool = True,
    context: CommandParameters = CommandParameters(),
) -> PackagePin:
    """
    Create a package from the working folder at ``source_url``, write it to ``target_url`` at
    ``<package_id>/<package_hash>/`` and append its line to the index there. Then move the working folder forward:
    its base package becomes the new package. A folder that is not a working folder yet becomes one.

    The package's content is every file that no dependency's BOM lists and no ``exclude`` glob matches. Its
    dependencies are the working folder's index, plus nested working folders that are unchanged against their base
    package and package folders found below the root. Every package of its closure must already be in the target's
    index (bottom-up) or in one of the ``closure_folders``, and no other package id in the index may differ from
    ``package_id`` only in case. Content paths that differ only in case are refused when the target is
    case-insensitive, and logged as a warning otherwise. A package holds regular files only: a symbolic link (or
    junction) anywhere below the working folder is refused unless an ``exclude`` glob matches it; linked folders are
    never walked.

    ``metadata`` files are written to the package's ``.metadata/`` and registered in its ``metadata[]``, so its
    ``package_hash`` covers them. The base package's other registered metadata is not kept; pass what the new
    package should have. When nothing else changed, create returns the base package instead of creating one if
    ``metadata`` is None or registers exactly the base package's other metadata files (all but BOM, dependency
    index, revision file and base record).

    For a first publication from an imported workspace, reusing an indexed hash also requires matching unknown
    definition fields and the complete opaque metadata-folder file tree. These values are outside the standard
    hash; a difference is refused during planning so pending imported data is not silently discarded.

    For a Hugging Face target (``hf://datasets/<owner>/<dataset>[@<branch>][/<subfolder>]``) the package is built in
    a local temporary folder and published as two commits: the package folder, then the index line.

    A caller that keeps its own record of packages needs no index in the target: it names the package folders of
    the closure in ``closure_folders`` and passes ``write_index=False``. The package is then written to the same
    place and no index line is appended. Only the definition of each closure folder is read and checked against its
    own ``package_hash``; the dependencies' metadata comes from the working folder's carried copies, as always.

    This is ``std_plan_create`` followed by ``std_apply_patch``: the definition is the last file of the package,
    its index line follows, and the working folder moves forward after that.

    :param source_url: Folder URL of the working folder.
    :param target_url: Storage location URL.
    :param package_id: ``package_id``; defaults to the working folder's default, else its base package's.
    :param license: License; defaults like ``package_id``.
    :param revision: Optional human-readable revision, registered in the package for display.
    :param metadata: Optional metadata files to register: each name ``com.nvidia.simready.<name>.json`` (a plain file
        name, not one of the standard's own files, each once), each content a JSON object.
    :param exclude: Globs on POSIX paths relative to the working folder's root of files that are not content: ``*``
        and ``?`` match within a folder, ``**`` spans folders. They never apply to dependency files or ``.metadata/``.
    :param closure_folders: Folder URLs of packages, wherever they are stored, that count as present in the target:
        a package of the closure found in one of them need not be in the target's index.
    :param write_index: Append the package's line to the target's index (default). False leaves the index as it is;
        a Hugging Face target then gets the package commit only.
    :param context: Optionally, global configuration parameters.
    :return: The pin of the created package.
    :raises FailedCommand: On invalid metadata files or exclude patterns, symbolic links, a dirty tree, unverifiable
        carried pins, conflicts, dependencies missing in the target and in the closure folders, or a closure folder
        that holds no valid package definition.
    :raises StorageOperationError: When storage operations fail.
    """
    planned = await plan_create(
        source_url,
        target_url,
        package_id=package_id,
        license_id=license,
        revision=revision,
        metadata=metadata,
        exclude=exclude,
        closure_folders=closure_folders,
        write_index=write_index,
    )
    pin = planned.plan.result
    published = await apply_std_patch(
        context, planned.plan.patch, f"Creating '{pin.package_id}'", hugging_face_heads=planned.heads, mismatches=planned.mismatches
    )
    commit = published.get(planned.definition_url or "")
    if commit is not None and planned.workspace is not None and not context.dry_run:
        # The address of a definition published to Hugging Face names its package commit, which exists only now.
        from wrapp.std.hf import HfRepository

        repo = HfRepository.from_url(target_url)
        in_repo = repo.path_in_repo(package_definition_relative_url(pin))
        workspace = planned.workspace.model_copy(
            update={"install_source": f"https://huggingface.co/datasets/{repo.repo_id}/resolve/{commit}/{in_repo}"}
        )
        await write_file(context, metadata_url(source_url, WORKSPACE_FILE), workspace.to_json_bytes())
    if planned.definition_url is not None:
        at_commit = f" at commit {commit}" if commit is not None else ""
        logger.info(f"Created '{pin.package_id}' ({pin.package_hash}) in '{target_url}'{at_commit}")
    return pin


# No CLI command: the planning functions are a Python API in this release (a decided exception to the rule that every
# public function has a command).
@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_plan_create(
    source_url: str,
    target_url: str,
    *,
    package_id: Optional[str] = None,
    license: Optional[str] = None,
    revision: Optional[str] = None,
    metadata: Optional[Sequence[MetadataFile]] = None,
    exclude: Optional[Sequence[str]] = None,
    closure_folders: Optional[Sequence[str]] = None,
    write_index: bool = True,
    context: CommandParameters = CommandParameters(),
) -> Plan[PackagePin]:
    """
    Plan what ``std_create`` with the same arguments would do, and write nothing. The result holds the pin
    ``std_create`` would return and the patch that creates the package and moves the working folder forward;
    ``std_apply_patch`` applies the patch on WRAPP's storage backends, and a caller with storage of its own applies
    it itself.

    The working folder is read as ``std_create`` reads it: it is walked, its own content is hashed to build the BOM,
    and the files of its dependencies are hashed to see that they are clean. In the target only the index is read,
    except when reusing an indexed hash for a first imported publication: its definition and opaque metadata are
    read to check that the imported data will be preserved.

    The patch holds:

    - a copy operation for every own content file, from the working folder (``src``) into
      ``<package_id>/<package_hash>/`` of the target (``dst``), naming the ``hashes`` and ``size`` of its BOM entry
      and the WRAPP hash of the file;
    - a copy operation without ``hashes`` for every file in the ``.metadata/`` of a carried dependency that its
      definition does not register (post-creation metadata, covered by no hash);
    - create-file operations for the package's definition, its BOM, its dependency index, its revision file, its
      base record, the ``metadata`` files and the carried metadata of its closure;
    - an append-file operation for the package's line in the target's index, unless ``write_index`` is False;
    - create-file operations that move the working folder forward: the carried copy of the new package, the carried
      metadata of dependencies found below the root, the dependency index when it changes, and the workspace file;
    - delete operations for the carried copy of the previous base package, when nothing needs it any more.

    When the package is already in the target's index, the patch only moves the working folder forward. When
    nothing changed against the base package, the result is the base package's pin and the patch is empty.

    For a Hugging Face target the workspace file names the definition by its ``hf://`` address on the branch.
    ``std_create`` names the package commit instead, which exists only after the package was published.

    :param source_url: Folder URL of the working folder.
    :param target_url: Storage location URL.
    :param package_id: ``package_id``; defaults to the working folder's default, else its base package's.
    :param license: License; defaults like ``package_id``.
    :param revision: Optional human-readable revision, registered in the package for display.
    :param metadata: Optional metadata files to register, as for ``std_create``.
    :param exclude: Globs of files that are not content, as for ``std_create``.
    :param closure_folders: Folder URLs of packages that count as present in the target, as for ``std_create``.
    :param write_index: False leaves the append-file operation for the target's index out.
    :param context: Optionally, global configuration parameters.
    :return: The pin and the patch.
    :raises FailedCommand: As ``std_create``, for everything it refuses before it writes.
    :raises StorageOperationError: When storage operations fail.
    """
    planned = await plan_create(
        source_url,
        target_url,
        package_id=package_id,
        license_id=license,
        revision=revision,
        metadata=metadata,
        exclude=exclude,
        closure_folders=closure_folders,
        write_index=write_index,
    )
    return planned.plan


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_content_bom(
    source_url: str,
    *,
    exclude: Optional[Sequence[str]] = None,
    context: CommandParameters = CommandParameters(),
) -> Bom:
    """
    The BOM of the own content that ``std_create`` would write for the working folder (or plain
    folder) at ``source_url`` with the same ``exclude`` globs, without writing anything; a plain folder stays a plain
    folder. ``content_hash`` of the result equals that of the package create would make, so it tells whether that
    content already exists as another package.

    Own content is selected as by ``std_create`` (files no dependency BOM lists, without definitions, ``.metadata/``
    and excluded files), with the same refusals that concern content: symbolic links that count, carried pins that
    don't verify, conflicts and dirty dependency files.

    :param source_url: Folder URL of the working folder or plain folder.
    :param exclude: Globs as for ``std_create``.
    :param context: Optionally, global configuration parameters.
    :return: The BOM (``items`` sorted by path; ``content_hash`` is its SHA-256 hex ``content_hash``).
    :raises FailedCommand: On a missing folder, a package folder, invalid exclude patterns, symbolic links, a dirty
        tree, unverifiable carried pins or conflicts.
    :raises StorageOperationError: When storage operations fail.
    """
    excludes = ExcludePatterns.compile(exclude)
    root = await read_source_root(source_url)
    return (await plan_content(root, excludes, root.label)).bom


# ---------------------------------------------------------------------------------------------------------------------
# Implementation
# ---------------------------------------------------------------------------------------------------------------------

_PARALLELISM = 16


async def gather_limited(coros: Iterable[Awaitable[T]], limit: int = _PARALLELISM) -> List[T]:
    """``asyncio.gather`` with at most ``limit`` awaitables running at once."""
    semaphore = asyncio.Semaphore(limit)

    async def _one(coro: Awaitable[T]) -> T:
        async with semaphore:
            return await coro

    return list(await asyncio.gather(*(_one(c) for c in coros)))


def _entry_name(item: ListEntry) -> str:
    return item.relative_path.replace("\\", "/").rstrip("/").split("/")[-1]


async def _list_folder(url: str) -> List[ListEntry]:
    """Entries of a folder; empty when it does not exist."""
    try:
        return [item async for item in wrapp_list_directory(url)]
    except StorageOperationError as e:
        if e.result in (Result.ERROR_NOT_FOUND, Result.ERROR_WRONG_TYPE):
            return []
        raise
    except FileNotFoundError:
        return []


@dataclass
class _Walk:
    """The source tree: content candidates (relative path -> URL), and the folders below the root holding a
    package definition or a workspace file."""

    files: Dict[str, str]
    package_folders: List[str]
    working_folders: List[str]


async def walk_source(source_url: str) -> _Walk:
    """Walk the source tree without descending into ``.metadata/`` folders."""
    result = _Walk(files={}, package_folders=[], working_folders=[])

    async def walk(url: str, prefix: str) -> None:
        subfolders = []
        for item in await _list_folder(url):
            name = _entry_name(item)
            if not name or name in (".", ".."):
                continue
            relative = join_relative(prefix, name)
            if is_folder(item):
                if name == METADATA_DIR:
                    if prefix and await _exists(join_url_path(url, METADATA_DIR, WORKSPACE_FILE)):
                        result.working_folders.append(prefix)
                else:
                    subfolders.append((join_url_path(url, name), relative))
            elif name == DEFINITION_FILE:
                if prefix:
                    result.package_folders.append(prefix)
            else:
                result.files[relative] = join_url_path(url, name)
        await gather_limited(walk(child_url, child_relative) for child_url, child_relative in subfolders)

    await walk(source_url, "")
    result.package_folders.sort()
    result.working_folders.sort()
    return result


async def _exists(url: str) -> bool:
    return await read_optional_file(url) is not None


@dataclass
class _Discovered:
    """A package found below the root that becomes a dependency, with the carried folders it brings."""

    entry: DependencyEntry
    store: Dict[str, Optional[PackageFolder]]
    incomplete: List[PackagePin]


async def _discover(root: Root, source_url: str, walked: _Walk, excludes: ExcludePatterns) -> List[_Discovered]:
    """Turn package folders and unchanged nested working folders below the root into dependencies at their folder,
    unless the root's closure already places that package there."""
    closure = compute_closure(root)
    covered = {(i.effective_path, i.pin.package_hash) for i in closure.instances}
    discovered: List[_Discovered] = []
    changed: List[str] = []
    claimed: List[str] = []
    candidates = sorted([(p, False) for p in walked.package_folders] + [(p, True) for p in walked.working_folders])
    for folder_path, is_working in candidates:
        enclosing = next((c for c in claimed if folder_path.startswith(c + "/")), None)
        if enclosing is not None:
            logger.warning(f"Ignoring '{folder_path}': it is inside '{enclosing}', which becomes a dependency itself")
            continue
        nested = await read_root(join_url_path(source_url, *folder_path.split("/")))
        if nested is None:
            continue
        if is_working:
            pin = nested.base_pin
            if pin is None or nested.base is None or not await _unchanged(nested, folder_path, walked.files, excludes):
                changed.append(folder_path)
                continue
            folder = nested.base
        else:
            assert nested.package is not None
            folder = nested.package
            pin = folder.pin()
        claimed.append(folder_path)
        if (folder_path, pin.package_hash) in covered:
            continue
        try:
            validate_install_path(folder_path)
        except ValueError as e:
            raise FailedCommand(f"Package '{pin.package_id}' found at '{folder_path}' can't become a dependency: {e}") from e
        store: Dict[str, Optional[PackageFolder]] = {h: f for h, f in nested.store.items() if f is not None}
        store[pin.package_hash] = folder
        store = {h: relocate(f, root.url) for h, f in store.items() if f is not None}
        entry = DependencyEntry(package_id=pin.package_id, package_hash=pin.package_hash_object(), install_path=folder_path)
        logger.info(f"Found package '{pin.package_id}' at '{folder_path}'; it becomes a dependency")
        incomplete = [p.to_pin() for p in (nested.workspace.incomplete_packages or [])] if nested.workspace is not None else []
        discovered.append(_Discovered(entry=entry, store=store, incomplete=incomplete))
    if changed:
        raise FailedCommand(
            "Working folders below the source have changes and can't be dependencies "
            f"(create them first, bottom-up): {', '.join(repr(p) for p in changed)}"
        )
    return discovered


async def _unchanged(nested: Root, folder_path: str, files: Dict[str, str], excludes: ExcludePatterns) -> bool:
    """True when a nested working folder holds exactly its base package: same index, same files. Excluded files
    (``excludes`` match their path relative to the outer root) that its base package doesn't list are ignored."""
    base = nested.base
    if base is None or base.bom is None:
        return False
    if (nested.index_bytes or None) != (base.index_bytes or None):
        return False
    closure = compute_closure(nested)
    owned = set(closure.files)
    prefix = folder_path + "/"
    own = {path[len(prefix) :]: url for path, url in files.items() if path.startswith(prefix)}
    expected = {item.relative_path: (item.hash or {})["sha256"] for item in base.bom.items}
    own = {path: url for path, url in own.items() if path not in owned and (path in expected or not excludes.matches(f"{prefix}{path}"))}
    if set(own) != set(expected):
        return False
    for path, url in own.items():
        actual, _size = await sha256_file(url)
        if actual != expected[path]:
            return False
    return True


def _with_discovered(root: Root, discovered: List[_Discovered]) -> Root:
    """The root with the discovered packages added to its index and store, and the packages nested working folders
    accepted as incomplete added to its workspace file (in memory only)."""
    if not discovered:
        return root
    entries = root.dependencies() + [d.entry for d in discovered]
    index = root.index.model_copy(update={"dependencies": entries}) if root.index is not None else DependencyIndex(dependencies=entries)
    store: Dict[str, Optional[PackageFolder]] = {}
    for d in discovered:
        store.update(d.store)
    combined = with_index(root, index, {h: f for h, f in store.items() if h not in root.store})
    incomplete = [pin for d in discovered for pin in d.incomplete]
    if incomplete:
        combined.workspace = with_incomplete(combined.workspace or WorkspaceFile(), incomplete)
    return combined


def _identity(root: Root, package_id: Optional[str], license_id: Optional[str], source_url: str) -> Tuple[str, str]:
    workspace = root.workspace
    base = root.base
    package_id = package_id or (workspace.package_id if workspace else None) or (base.definition.package_id if base else None)
    license_id = license_id or (workspace.license if workspace else None) or (base.definition.license if base else None)
    if not package_id or not license_id:
        raise FailedCommand(f"No package_id and license for the package created from '{source_url}': pass them, or set them with std init")
    try:
        validate_package_id(package_id)
    except ValueError as e:
        raise FailedCommand(f"Invalid package_id for '{source_url}': {e}") from e
    return package_id, license_id


def _check_bottom_up(
    closure: Closure, package_id: str, target_url: str, lines: List[RepositoryIndexLine], named: Optional[Set[str]]
) -> None:
    """Bottom-up rule (SDD "Publishing"): every package of the closure must already be in the target's index, or in a
    closure folder the caller named (``named``: their ``package_hash`` values, None when none were given)."""
    missing = sorted(
        f"'{pin.package_id}' (package_hash {pin.package_hash})"
        for pin in closure.all_pins()
        if not find_by_hash(lines, pin.package_hash) and pin.package_hash not in (named or ())
    )
    if missing:
        where = "that location's index" if named is None else "that location's index or in the closure folders"
        hint = "" if named is None else ", or name their package folders"
        raise FailedCommand(
            f"Can't create '{package_id}' in '{target_url}' before its dependencies: {', '.join(missing)} "
            f"not found in {where}; create or mirror them there first{hint}"
        )


async def _check_dependency_files(closure: Closure, files: Dict[str, str]) -> None:
    """Refuse when an installed dependency file is modified or missing (dirty check)."""
    expected = sorted(closure.expected_files().items())
    present = [(path, sha256) for path, sha256 in expected if path in files]
    digests = dict(zip([path for path, _sha in present], await digest_files([files[path] for path, _sha in present])))
    results: List[Tuple[str, str]] = []
    for path, sha256 in expected:
        if path not in files:
            results.append(("missing", path))
        elif digests[path] is None or digests[path].sha256 != sha256:  # type: ignore[union-attr]
            results.append(("modified", path))
    if results:
        parts = []
        for kind in ("modified", "missing"):
            paths = [p for k, p in results if k == kind]
            if paths:
                parts.append(f"{kind}: " + ", ".join(f"'{p}'" for p in paths))
        raise FailedCommand(
            f"The installed dependencies in '{closure.root_url}' are not clean ({'; '.join(parts)}). "
            "Restore the files or reinstall the dependencies before creating the package."
        )


# Registered metadata that create writes itself; the base package's other registered metadata is what callers pass.
_CREATE_METADATA = (BOM_FILE, DEPENDENCIES_FILE, REVISION_FILE, BASE_FILE)


def _other_metadata(definition: PackageDefinition) -> Set[Tuple[str, str]]:
    """(name, sha256) of the registered metadata files of ``definition`` that create doesn't write itself."""
    return {(e.name, e.hash["sha256"]) for e in definition.metadata if e.name not in _CREATE_METADATA}


def _unchanged_against_base(
    base: PackageFolder,
    package_id: str,
    license_id: str,
    items: List[PackageStandardBomItem],
    combined: Root,
    revision: Optional[str],
    metadata: Optional[Dict[str, bytes]],
) -> bool:
    """True when create would only repeat the base package: same identity and license, the same own files, the same
    dependencies, no new revision and, when metadata files are given, exactly the base package's other registered
    metadata."""
    if base.bom is None or revision is not None:
        return False
    if (package_id, license_id) != (base.definition.package_id, base.definition.license):
        return False
    if metadata is not None and {(name, sha256_bytes(data)) for name, data in metadata.items()} != _other_metadata(base.definition):
        return False
    files = {(i.relative_path, (i.hash or {})["sha256"]) for i in items}
    if files != {(i.relative_path, (i.hash or {})["sha256"]) for i in base.bom.items}:
        return False
    return not dependency_changes(combined.dependencies(), base.dependencies())


def _check_metadata(metadata: Optional[Sequence[MetadataFile]], source_url: str) -> Optional[Dict[str, bytes]]:
    """The metadata files to register (name -> bytes), None when none were given. FailedCommand for an invalid name,
    a name given twice, or content that is not a JSON object."""
    if metadata is None:
        return None
    files: Dict[str, bytes] = {}
    for item in metadata:
        if not isinstance(item, MetadataFile):
            raise FailedCommand(f"Invalid metadata for the package created from '{source_url}': expected MetadataFile, got {item!r}")
        try:
            validate_metadata_name(item.name)
        except ValueError as e:
            raise FailedCommand(f"Invalid metadata file for the package created from '{source_url}': {e}") from e
        if item.name in files:
            raise FailedCommand(f"Metadata file '{item.name}' is given twice for the package created from '{source_url}'")
        if not isinstance(item.data, (bytes, bytearray)):
            raise FailedCommand(f"Metadata file '{item.name}' must be given as bytes")
        try:
            parsed = json.loads(bytes(item.data).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise FailedCommand(f"Metadata file '{item.name}' is not valid JSON: {e}") from e
        if not isinstance(parsed, dict):
            raise FailedCommand(f"Metadata file '{item.name}' must contain a JSON object")
        files[item.name] = bytes(item.data)
    return files


def _check_content_paths(paths: List[str], source_url: str) -> None:
    """Refuse file names a BOM can't list (e.g. with backslashes)."""
    invalid = []
    for path in paths:
        try:
            validate_relative_file_path(path)
        except ValueError:
            invalid.append(path)
    if invalid:
        raise FailedCommand(f"Files in '{source_url}' have names a package can't hold: {describe_paths(invalid)}; rename or exclude them")


def _check_links(links: List[Link], source_url: str) -> None:
    """Refuse symbolic links (and junctions): a package holds regular files only."""
    if links:
        raise FailedCommand(
            f"'{source_url}' holds symbolic links, and a package holds regular files only: "
            f"{describe_paths([link.path for link in links])}. Replace them with the files they point to, or exclude them"
        )


def _registered_files(index_bytes: Optional[bytes], revision: Optional[str], base: Optional[PackagePin]) -> Dict[str, bytes]:
    files: Dict[str, bytes] = {}
    if index_bytes is not None:
        files[DEPENDENCIES_FILE] = index_bytes
    if revision is not None:
        try:
            files[REVISION_FILE] = RevisionFile(revision=revision).to_json_bytes()
        except ValueError as e:
            raise FailedCommand(f"Invalid revision {revision!r}: {e}") from e
    if base is not None:
        files[BASE_FILE] = BaseRecord(base_package=PinObject.from_pin(base)).to_json_bytes()
    return files


async def read_source_root(source_url: str) -> Root:
    """The working folder at ``source_url``, or an in-memory working folder for a plain folder. FailedCommand for a
    missing folder or a package (packages are immutable)."""
    if not await wrapp_url_is_folder(source_url):
        raise FailedCommand(f"Source folder '{source_url}' does not exist")
    root = await read_root(source_url)
    if root is not None and root.package is not None:
        raise FailedCommand(
            f"'{definition_url(source_url)}' is a package ('{root.package.definition.package_id}'); packages are immutable. "
            "Run 'wrapp std init' on it to turn it into a working folder first"
        )
    return root if root is not None else Root(url=source_url, workspace=WorkspaceFile())


@dataclass
class PlannedContent:
    """What create takes from a working folder: the root with discovered dependencies (``combined``), its closure,
    the own content files ``own`` ((relative path, URL), sorted), what they hash to (``digests``, same order), their
    BOM ``items`` (same order) and the BOM."""

    combined: Root
    closure: Closure
    own: List[Tuple[str, str]]
    digests: List[ContentDigest]
    items: List[PackageStandardBomItem]
    bom: Bom


async def plan_content(root: Root, excludes: ExcludePatterns, label: str, *, wrapp_hash: bool = False) -> PlannedContent:
    """Select and hash the own content of the working folder ``root`` exactly as create does, writing nothing. With
    ``wrapp_hash``, the WRAPP hash of each file is taken in the same pass.

    Walks the folder (never into ``.metadata/`` or linked folders), discovers packages and unchanged working folders
    below it as dependencies, and refuses symbolic links that count, carried pins that don't verify, conflicts and
    dirty dependency files. Own content is every file no dependency BOM lists that is not a definition, not in
    ``.metadata/`` and not excluded.
    """
    source_url = root.url
    walked = await walk_source(source_url)
    links = await find_links(source_url)
    _check_links(links_that_count(links, excludes, ()), source_url)
    for link in links:
        walked.files.pop(link.path, None)  # excluded links are no content (and linked folders were never walked)
    discovered = await _discover(root, source_url, walked, excludes)
    combined = _with_discovered(root, discovered)
    closure = compute_closure(combined)
    check_closure(closure, label)
    _check_links(links_that_count(links, excludes, closure.files), source_url)
    await _check_dependency_files(closure, walked.files)

    own = sorted(
        (path, url)
        for path, url in walked.files.items()
        if path not in closure.files and not is_excluded_from_content(path) and not excludes.matches(path)
    )
    _check_content_paths([path for path, _url in own], source_url)
    digests: List[ContentDigest] = []
    for (_path, url), digest in zip(own, await digest_files([url for _path, url in own], wrapp_hash=wrapp_hash)):
        if digest is None:
            raise StorageOperationError(f"Can't read {url}: {Result.ERROR_NOT_FOUND}", Result.ERROR_NOT_FOUND)
        digests.append(digest)
    items = [PackageStandardBomItem(relative_path=path, size=d.size, hash=dict(d.hashes)) for (path, _url), d in zip(own, digests)]
    return PlannedContent(combined=combined, closure=closure, own=own, digests=digests, items=items, bom=make_bom(items))


@dataclass
class PlannedCreate:
    """A planned create: the public plan, and what the executing command needs besides. ``heads`` maps a Hugging
    Face target to the branch head its index was read at, on top of which the package is committed.
    ``definition_url`` is where the package's definition is written, None when the patch writes no package.
    ``workspace`` is the working folder's workspace file as the patch writes it. ``mismatches`` maps the destination
    of each content copy to create's message for a copy that does not match."""

    plan: Plan[PackagePin]
    heads: Dict[str, str] = field(default_factory=dict)
    mismatches: Dict[str, str] = field(default_factory=dict)
    definition_url: Optional[str] = None
    workspace: Optional[WorkspaceFile] = None


def _has_import_defaults(workspace: Optional[WorkspaceFile]) -> bool:
    return workspace is not None and bool(
        workspace.imported_metadata
        or workspace.imported_metadata_folders
        or workspace.imported_definition
        or (workspace.import_source is not None and workspace.base_package is None)
    )


def _check_import_output_paths(paths: Iterable[str], destination: str, *, case_check: bool) -> None:
    """Preflight the complete imported file tree, including file/directory ancestors and generated metadata."""
    files = set(paths)
    prefixes: Set[str] = set()
    for path in files:
        parts = path.split("/")
        prefixes.update("/".join(parts[:index]) for index in range(1, len(parts)))
    conflicts = files.intersection(prefixes)
    if conflicts:
        raise FailedCommand(f"Conflicting imported metadata paths are both files and folders: {describe_paths(sorted(conflicts))}")
    if case_check:
        check_case_only_paths(destination, files | prefixes, "Creating imported metadata")


async def _check_import_reuse(definition: PackageDefinition, imported_files: Dict[str, str], package_url: str) -> None:
    """Do not consume pending imported data unless the indexed immutable publication already preserves it."""

    def conflict(detail: str) -> FailedCommand:
        return FailedCommand(f"Cannot reuse the same package hash for '{definition.package_id}': {detail}; existing packages are immutable")

    url = definition_url(package_url)
    data = await read_optional_file(url)
    if data is None:
        raise conflict(f"the indexed package definition '{url}' is missing")
    published = parse_definition(data, url)
    if published.pin() != definition.pin() or check_definition_hash(published) is not None:
        raise conflict(f"the indexed package definition '{url}' does not match its expected pin")

    # JSON comparison preserves distinctions such as true versus 1, unlike Python dict equality.
    def canonical(value: Optional[Dict]) -> str:
        return json.dumps(value or {}, sort_keys=True, separators=(",", ":"))

    if canonical(published.model_extra) != canonical(definition.model_extra):
        raise conflict("imported definition fields differ from the published package")
    existing_files = await opaque_metadata_files(package_url)
    if set(imported_files) != set(existing_files):
        raise conflict("imported opaque metadata paths differ from the published package")
    # Keep leases/content bounded even for thousands of multi-GB opaque files. digest_file streams through
    # the common materialization and CPU hashing helpers; only one pair is processed at a time.
    for path in sorted(imported_files):
        incoming = await digest_file(imported_files[path])
        existing = await digest_file(existing_files[path])
        if incoming is None or existing is None or (incoming.size, incoming.sha256) != (existing.size, existing.sha256):
            raise conflict(f"imported opaque metadata file '{path}' differs from the published package")


async def plan_create(
    source_url: str,
    target_url: str,
    *,
    package_id: Optional[str],
    license_id: Optional[str],
    revision: Optional[str],
    metadata: Optional[Sequence[MetadataFile]],
    exclude: Optional[Sequence[str]],
    closure_folders: Optional[Sequence[str]],
    write_index: bool,
) -> PlannedCreate:
    """What :func:`std_plan_create` returns, with what :func:`std_create` needs to publish to Hugging Face."""
    extra_metadata = _check_metadata(metadata, source_url)
    excludes = ExcludePatterns.compile(exclude)
    named = await closure_folder_hashes(closure_folders) if closure_folders is not None else None
    root = await read_source_root(source_url)
    package_id, license_id = _identity(root, package_id, license_id, source_url)
    imported_metadata, imported_files = (
        await pending_import_files(root.workspace, source_url, overridden=extra_metadata or {}) if root.workspace is not None else ({}, {})
    )

    index_url = index_url_for(target_url)
    index_read_url = index_url
    location = index_folder_url(index_url)
    heads: Dict[str, str] = {}
    if is_hf_repository(target_url):
        # Imported lazily: `import wrapp` must not load native storage backends.
        from wrapp.std.hf import HfRepositoryWriter

        writer = HfRepositoryWriter(target_url)
        # Every check runs against the index at the branch head that the package commit will have as its parent.
        heads[location] = await writer.head()
        index_bytes, lines = await writer.read_index(heads[location])
        index_read_url = writer.repo.url_at(heads[location], REPOSITORY_INDEX_FILE)
    else:
        index_bytes = await read_optional_file(index_url)
        lines = parse_repository_index(index_bytes, index_url) if index_bytes is not None else []

    content = await plan_content(root, excludes, package_id, wrapp_hash=True)
    combined, closure, own, items, bom_bytes = content.combined, content.closure, content.own, content.items, content.bom.to_json_bytes()
    _check_bottom_up(closure, package_id, target_url, lines, named)
    check_case_only_ids([package_id], [line.package_id for line in lines], target_url, f"Creating '{package_id}'")
    if not heads:
        check_case_only_paths(location, [path for path, _url in own], f"Creating '{package_id}'")
    warn_case_only_paths([path for path, _url in own] + list(closure.files), f"'{package_id}'")

    dependency_index = combined.index.to_json_bytes() if combined.index is not None and combined.dependencies() else None
    base = root.base
    if base is not None and _unchanged_against_base(base, package_id, license_id, items, combined, revision, extra_metadata):
        logger.info(f"'{source_url}' is unchanged against its base package '{base.definition.package_id}'; nothing to create")
        return PlannedCreate(plan=Plan(result=base.pin(), patch=Patch()))
    registered = {**imported_metadata, **_registered_files(dependency_index, revision, root.base_pin), **(extra_metadata or {})}
    extra_fields = base.definition.model_dump() if base is not None else (root.workspace.imported_definition if root.workspace else None)
    definition = build_definition(package_id, license_id, bom_bytes, registered, extra_fields=extra_fields)
    pin = definition.pin()
    new_metadata = {f"{METADATA_DIR}/{BOM_FILE}": bom_bytes, **{f"{METADATA_DIR}/{name}": data for name, data in registered.items()}}
    if _has_import_defaults(root.workspace):
        # A first imported publication can acquire dependencies before create. Their carried definitions
        # are always written, so include their paths/prefixes alongside the imported metadata tree.
        carried_paths = [f"{carried_folder_relative_path(package_hash)}/{DEFINITION_FILE}" for package_hash in reachable_hashes(combined)]
        _check_import_output_paths(
            [path for path, _url in own] + list(imported_files) + list(new_metadata) + [DEFINITION_FILE] + carried_paths,
            location,
            case_check=not heads,
        )
    relative_url = package_definition_relative_url(pin)
    written_url = _written_definition_url(target_url, relative_url)

    patch = Patch()
    planned = PlannedCreate(plan=Plan(result=pin, patch=patch), heads=heads)
    existing_lines = find_by_hash(lines, pin.package_hash)
    if existing_lines:
        if _has_import_defaults(root.workspace):
            if existing_lines[0].to_pin() != pin:
                raise FailedCommand(
                    f"Cannot reuse the same package hash for '{package_id}': the indexed pin does not match the imported package"
                )
            existing_folder = resolve_line_folder(index_read_url, existing_lines[0])
            await _check_import_reuse(definition, imported_files, existing_folder)
            written_url = definition_url(existing_folder)
        logger.info(f"'{package_id}' ({pin.package_hash}) is already in '{target_url}'; nothing to write")
    else:
        # The package: its content, the carried metadata of its closure, its own metadata, its definition and its line.
        package_url = join_url_path(location, *package_relative_location(pin).split("/"))
        for (path, url), digest in zip(own, content.digests):
            planned.mismatches[file_url(package_url, path)] = f"'{path}' changed while the package was being created; run create again"
            patch.add(
                PatchOpCopy(
                    src=url,
                    dst=file_url(package_url, path),
                    hash=digest.wrapp_hash,
                    hashes=dict(digest.hashes),
                    size=digest.size,
                    item_type=ItemType.file,
                    explanation=f"Content file '{path}' of '{package_id}'",
                )
            )
        for path, url in sorted(imported_files.items()):
            patch.add(
                PatchOpCopy(
                    src=url,
                    dst=file_url(package_url, path),
                    item_type=ItemType.file,
                    explanation=f"Imported metadata file '{path}' of '{package_id}'",
                )
            )
        dependencies = Root(url=combined.url, index=combined.index, store=combined.store)
        carried_hashes = reachable_hashes(dependencies)
        for package_hash in sorted(carried_hashes):
            folder = combined.store[package_hash]
            assert folder is not None  # a missing carried folder is a closure problem
            prefix = carried_folder_relative_path(package_hash)
            carried = await carried_copy_files(folder)
            for rel, data in carried.files.items():
                patch.add(PatchOpCreateFile(dst=file_url(package_url, f"{prefix}/{rel}"), data=data))
            for rel, url in carried.extra.items():
                patch.add(
                    PatchOpCopy(
                        src=url,
                        dst=file_url(package_url, f"{prefix}/{rel}"),
                        item_type=ItemType.file,
                        explanation=f"Post-creation metadata file '{rel}' of '{folder.definition.package_id}'",
                    )
                )
        for rel, data in new_metadata.items():
            patch.add(PatchOpCreateFile(dst=file_url(package_url, rel), data=data))
        planned.definition_url = definition_url(package_url)
        patch.add(PatchOpCreateFile(dst=planned.definition_url, data=definition.to_json_bytes()))
        if write_index:
            line = make_index_line(pin, relative_url, revision=revision)
            patch.add(PatchOpAppendFile(dst=index_url, data=index_line_bytes(line)))

    planned.workspace = await _move_forward(patch, root, combined, definition, new_metadata, written_url)
    return planned


def _written_definition_url(target_url: str, relative_url: str) -> str:
    return join_url_path(index_folder_url(index_url_for(target_url)), *relative_url.split("/"))


async def _move_forward(
    patch: Patch,
    root: Root,
    combined: Root,
    definition: PackageDefinition,
    new_metadata: Dict[str, bytes],
    written_url: str,
) -> WorkspaceFile:
    """Add the operations that make the new package the working folder's base: carry it, carry discovered
    dependencies, adopt the package's index, update the workspace file, and drop carried folders that the new workspace
    no longer reaches. Returns the workspace file the patch writes."""
    pin = definition.pin()
    source_url = root.url
    files = {DEFINITION_FILE: definition.to_json_bytes(), **new_metadata}
    prefix = carried_folder_relative_path(pin.package_hash)
    for rel, data in files.items():
        patch.add(PatchOpCreateFile(dst=file_url(source_url, f"{prefix}/{rel}"), data=data))
    for package_hash, folder in combined.store.items():
        if package_hash in root.store or folder is None:
            continue
        carried_prefix = carried_folder_relative_path(package_hash)
        for rel, data in snapshot_files(folder).items():
            patch.add(PatchOpCreateFile(dst=file_url(source_url, f"{carried_prefix}/{rel}"), data=data))
    if combined.index_bytes is not None and combined.dependencies() and combined.index_bytes != root.index_bytes:
        patch.add(PatchOpCreateFile(dst=metadata_url(source_url, DEPENDENCIES_FILE), data=combined.index_bytes))
    workspace = (combined.workspace or WorkspaceFile()).model_copy(
        update={
            "base_package": PinObject.from_pin(pin),
            "install_source": written_url,
            "imported_metadata": None,
            "imported_metadata_folders": None,
            "imported_definition": None,
        }
    )
    patch.add(PatchOpCreateFile(dst=metadata_url(source_url, WORKSPACE_FILE), data=workspace.to_json_bytes()))
    moved = Root(url=source_url, workspace=workspace, index=combined.index, store=combined.store)
    for package_hash in sorted(reachable_hashes(root) - reachable_hashes(moved)):
        old_prefix = carried_folder_relative_path(package_hash)
        listed = await list_tree(file_url(source_url, old_prefix))
        if listed is None:
            raise FailedCommand(f"Can't remove carried folder '{old_prefix}': storage of '{source_url}' does not support listing")
        for rel in listed:
            patch.add(PatchOpDelete(url=file_url(source_url, f"{old_prefix}/{rel}")))
    return workspace
