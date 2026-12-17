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

"""``wrapp std status``: offline check of a workspace against its closure."""

import asyncio
import os
from typing import (
    Dict,
    List,
    Optional,
    Sequence,
    Set,
)

import typer

from wrapp.datastructures.authentication import capture_auth
from wrapp.datastructures.catalog import Catalog
from wrapp.datastructures.command_context import (
    CommandParameters,
    context_from_params,
)
from wrapp.options import (
    AuthOption,
    DebugLevelFlag,
    InteractiveAuthFlag,
    JsonLoggingFlag,
    LogFileOption,
    VerboseFlag,
)
from wrapp.std.catalogs import (
    ListedFile,
    listed_files,
    verified_files,
)
from wrapp.std.closure import (
    Closure,
    dependency_changes,
    load_closure,
)
from wrapp.std.commands._cli import (
    StdOutputFormat,
    StdOutputFormatOption,
    run_cli,
    std_app,
)
from wrapp.std.model import (
    STATUS_ADDED,
    STATUS_CHANGED,
    STATUS_LINK,
    STATUS_MISSING,
    STATUS_MODIFIED,
    STATUS_REMOVED,
    StatusItem,
    is_excluded_from_content,
)
from wrapp.std.output import (
    is_clean,
    status_output,
)
from wrapp.std.paths import (
    ExcludePatterns,
    find_links,
    is_link,
    links_that_count,
    local_path,
)
from wrapp.std.transfer import digest_files
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.logging import log_args
from wrapp.utils.storage import (
    Result,
    wrapp_list_directory,
    wrapp_list_directory_supported,
    wrapp_list_file_tree,
    wrapp_list_file_tree_supported,
)
from wrapp.utils.utils import (
    StorageOperationError,
    is_folder,
    is_regular_file,
    join_url_path,
)
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd


@std_app.command(name="status")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_status_command(
    workspace: str = typer.Argument(..., help="Folder URL of the working folder (or package)"),
    exclude: Optional[List[str]] = typer.Option(
        None, "--exclude", help="Glob (relative to the root; ** spans folders) of files that are not own content; repeatable"
    ),
    catalog: Optional[str] = typer.Option(
        None, "--catalog", help="File name of a catalog of the folder with the SHA-256 of every file; its files are then not hashed"
    ),
    verify: bool = typer.Option(False, "--verify", help="With --catalog, hash the files the catalog lists again"),
    output_format: StdOutputFormat = StdOutputFormatOption,
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    Report modified and missing dependency files, pin and metadata mismatches, conflicts and symbolic
    links (exit code 1 when any, also with a JSON document), and the working folder's own changes against its base package.
    """
    context, _ = context_from_params()

    async def _status_from_cli() -> List[StatusItem]:
        loaded = await Catalog.load(catalog) if catalog else None
        return await std_status(workspace, exclude=exclude, catalog=loaded, verify=verify, context=context)

    items = await run_cli(f"std status '{workspace}'", context, _status_from_cli())
    if output_format == StdOutputFormat.json:
        print(status_output(items).model_dump_json())
    else:
        for item in items:
            print(f"{item.kind}\t{item.path}\t{item.message}")
    if not is_clean(items):
        raise typer.Exit(1)
    if output_format == StdOutputFormat.normal:
        print("clean")


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_status(
    workspace_url: str,
    *,
    exclude: Optional[Sequence[str]] = None,
    catalog: Optional[Catalog] = None,
    verify: bool = False,
    context: CommandParameters = CommandParameters(),
) -> List[StatusItem]:
    """
    Offline status of the working folder (or package) at ``workspace_url``. Checks carried pins and
    dependency files against the closure BOMs at their effective paths, and compares the working folder's own
    content with its base package (``changed``, ``added``, ``removed``; for a package root, files no BOM lists are
    ``added``) and its direct dependency index with the base package's (``dependency_added``, ``dependency_removed``,
    ``dependency_changed``, keyed by ``package_id`` and install path; ``path`` is the install path). An empty result
    means ``std_create`` with the same ``exclude`` globs and no new revision or metadata finds nothing to create.

    Files matching an ``exclude`` glob are not own content: they are never ``added`` or ``changed``, and a base
    package file they match is ``removed``, as ``std_create`` with the same patterns would leave it out. Excludes never
    apply to dependency files or ``.metadata/``. Symbolic links (and junctions) are ``link`` findings, which make the
    tree dirty, unless excluded; linked folders are not walked.

    Without a ``catalog`` the folder is listed and its files are hashed. A caller that already knows what is in the
    folder passes a ``Catalog`` of it. The status is then computed from the catalog: only the definition and the
    ``.metadata/`` files are read at ``workspace_url``, and no content file is listed, read or looked for, so the
    content need not be there. The catalog is trusted. It must list every content file below the root with its
    ``size`` and its SHA-256 in ``hashes["sha256"]``; a file it doesn't list reads as missing. Entries for definition
    files and inside ``.metadata/`` are optional. ``root``, ``source_path`` and ``hash`` of the catalog are not read.
    Symbolic links are not looked for: a catalog lists regular files only.

    With ``verify`` the catalog is not trusted for content: it still says which files exist, and each of them is
    hashed again at ``workspace_url``. A listed file that is not there reads as missing, files that differ from the
    catalog are logged as a warning, and symbolic links are reported as without a catalog. ``std_verify`` always
    hashes and takes no catalog.

    :param workspace_url: Folder URL of the working folder or package.
    :param exclude: Globs on POSIX paths relative to the root: ``*`` and ``?`` match within a folder, ``**`` spans
        folders.
    :param catalog: A catalog of the folder, trusted in place of listing and hashing its files.
    :param verify: With ``catalog``, hash the listed files again. Without a catalog every file is hashed anyway.
    :param context: Optionally, global configuration parameters.
    :return: The findings; an empty list means clean and unchanged. Only ``changed``/``added``/``removed`` findings,
        and ``metadata_missing`` warnings for packages installed as incomplete, mean the tree is clean.
    :raises FailedCommand: When the folder is neither a working folder nor a package, the metadata cannot be parsed,
        or the catalog lists a content file twice or without a ``sha256``.
    :raises StorageOperationError: When storage operations fail.
    """
    excludes = ExcludePatterns.compile(exclude)
    folder: Optional[Dict[str, ListedFile]] = None
    if catalog is not None:
        folder = listed_files(catalog, workspace_url)
        if verify:
            folder = await verified_files(workspace_url, folder)
    closure = await load_closure(workspace_url)
    items: List[StatusItem] = list(closure.problems)
    items.extend(closure.warnings)
    items.extend(closure.conflict_items())
    items.extend(await check_installed_files(closure, folder))
    links = await find_links(closure.root_url) if folder is None or verify else []
    label = closure.root.label
    items.extend(
        StatusItem(
            kind=STATUS_LINK,
            path=link.path,
            package_id=label,
            message=f"'{link.path}' is a symbolic link; a package holds regular files only "
            "(replace it with the files it points to, or exclude it)",
        )
        for link in links_that_count(links, excludes, closure.files)
    )
    items.extend(await find_own_changes(closure, excludes, {link.path for link in links}, folder))
    items.extend(find_dependency_changes(closure))
    return sorted(items, key=lambda i: (i.path, i.kind, i.message))


def _relative_path_parts(relative_path: str) -> List[str]:
    return [p for p in relative_path.split("/") if p]


async def _hash_files(root_url: str, paths: Sequence[str]) -> List[Optional[ListedFile]]:
    """The files at ``paths`` below ``root_url`` as they hash now (streamed), None for a missing file."""
    digests = await digest_files([join_url_path(root_url, *_relative_path_parts(path)) for path in paths])
    return [None if digest is None else ListedFile(sha256=digest.sha256, size=digest.size) for digest in digests]


async def check_installed_files(closure: Closure, folder: Optional[Dict[str, ListedFile]] = None) -> List[StatusItem]:
    """Compare every file the closure BOMs list at its effective path with the file on storage, or with the file
    ``folder`` holds at that path when the caller's catalog says what is in the folder.

    Paths with a file conflict are reported as conflicts by the closure and skipped here.
    """
    conflicting = {c.path for c in closure.conflicts if c.kind == "file"}
    paths = [path for path in closure.files if path not in conflicting]
    found = [folder.get(path) for path in paths] if folder is not None else await _hash_files(closure.root_url, paths)
    results: List[StatusItem] = []
    for path, digest in zip(paths, found):
        owner = closure.owners(path)[0]
        package_id = owner.instance.pin.package_id
        if digest is None:
            results.append(
                StatusItem(kind=STATUS_MISSING, path=path, package_id=package_id, message=f"'{path}' of '{package_id}' is missing")
            )
        elif (digest.size is not None and digest.size != owner.item.size) or digest.sha256 != owner.sha256:
            results.append(
                StatusItem(
                    kind=STATUS_MODIFIED,
                    path=path,
                    package_id=package_id,
                    message=f"'{path}' of '{package_id}' was modified (expected sha256 {owner.sha256}, got {digest.sha256})",
                )
            )
    return results


def _local_relative_files(root: str) -> List[str]:
    """The files below the local folder ``root`` as local storage lists them (``os.walk`` without following links),
    except that a linked folder is never walked: ``os.walk`` follows Windows junctions."""
    files: List[str] = []
    for base, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if not is_link(os.path.join(base, name))]
        relative = os.path.relpath(base, root)
        prefix = "" if relative == "." else relative.replace(os.sep, "/") + "/"
        files.extend(prefix + name for name in names)
    return files


async def list_relative_files(url: str) -> Optional[List[str]]:
    """Relative POSIX paths of all regular files below the folder ``url``; a linked folder is never walked.

    An empty list when the folder does not exist; None when the storage cannot list folders.
    """
    root = local_path(url)
    if root is not None:
        return sorted(await asyncio.to_thread(_local_relative_files, root))
    files: List[str] = []

    async def _walk(folder_url: str, prefix: str) -> None:
        use_tree = wrapp_list_file_tree_supported(folder_url)
        entries = wrapp_list_file_tree(folder_url) if use_tree else wrapp_list_directory(folder_url)
        async for entry in entries:
            name = entry.relative_path.strip("/")
            if not name:
                continue
            rel = f"{prefix}/{name}" if prefix else name
            if is_regular_file(entry):
                files.append(rel)
            elif is_folder(entry) and not use_tree:
                await _walk(join_url_path(folder_url, *_relative_path_parts(name)), rel)

    if not wrapp_list_file_tree_supported(url) and not wrapp_list_directory_supported(url):
        return None
    try:
        await _walk(url, "")
    except StorageOperationError as e:
        if e.result in (Result.ERROR_NOT_FOUND, Result.ERROR_WRONG_TYPE):
            return []
        raise
    return sorted(files)


def find_dependency_changes(closure: Closure) -> List[StatusItem]:
    """A working folder's direct dependencies compared with its base package's (all are added without a base):
    ``dependency_added``, ``dependency_removed`` or ``dependency_changed`` (same ``package_id`` and install path,
    another ``package_hash``). ``path`` is the entry's install path."""
    root = closure.root
    if not root.is_working_folder:
        return []
    base = root.base
    items: List[StatusItem] = []
    for kind, new, old in dependency_changes(root.dependencies(), base.dependencies() if base is not None else []):
        entry = new if new is not None else old
        assert entry is not None
        where = f"dependency '{entry.package_id}' at '{entry.resolved_install_path}'"
        if old is None:
            message = f"{where} is new"
        elif new is None:
            message = f"{where} of the base package was removed"
        else:
            message = f"{where} is pinned to {new.package_hash_hex} instead of the base package's {old.package_hash_hex}"
        items.append(StatusItem(kind=kind, path=entry.resolved_install_path, package_id=entry.package_id, message=message))
    return items


async def find_own_changes(
    closure: Closure,
    excludes: Optional[ExcludePatterns] = None,
    links: Optional[Set[str]] = None,
    folder: Optional[Dict[str, ListedFile]] = None,
) -> List[StatusItem]:
    """Files that no closure BOM lists (definitions, ``.metadata/``, ``excludes`` and ``links`` left out), compared
    with the working folder's base package: ``changed``, ``added`` or ``removed``. A base file that an exclude pattern
    matches is ``removed``. For a package root, every such file is ``added``. The files are those on storage, or
    those of ``folder`` when the caller's catalog says what is in the folder."""
    files = sorted(folder) if folder is not None else await list_relative_files(closure.root_url)
    if files is None:
        return []
    excludes = excludes or ExcludePatterns()
    links = links or set()
    listed = set(closure.files)
    own = [path for path in files if path not in listed and not is_excluded_from_content(path) and path not in links]
    excluded = {path for path in own if excludes.matches(path)}
    own = [path for path in own if path not in excluded]
    base = closure.root.base
    label = closure.root.label
    expected: Dict[str, str] = {}
    if base is not None and base.bom is not None:
        expected = {item.relative_path: (item.hash or {})["sha256"] for item in base.bom.items}
    items: List[StatusItem] = []
    known = [path for path in own if path in expected]
    found: Sequence[Optional[ListedFile]] = (
        [folder[path] for path in known] if folder is not None else await _hash_files(closure.root_url, known)
    )
    digests = dict(zip(known, found))
    for path in own:
        if path not in expected:
            items.append(StatusItem(kind=STATUS_ADDED, path=path, package_id=label, message=f"'{path}' is new"))
        elif digests[path] is not None and digests[path].sha256 != expected[path]:  # type: ignore[union-attr]
            items.append(StatusItem(kind=STATUS_CHANGED, path=path, package_id=label, message=f"'{path}' differs from the base package"))
    on_disk = set(files) - excluded
    items.extend(
        StatusItem(
            kind=STATUS_REMOVED,
            path=path,
            package_id=label,
            message=f"'{path}' of the base package is excluded" if path in excluded else f"'{path}' of the base package was removed",
        )
        for path in sorted(expected)
        if path not in on_disk and path not in listed and path not in links
    )
    return items
