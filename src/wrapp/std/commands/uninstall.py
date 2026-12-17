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

"""``wrapp std uninstall``: remove a direct dependency from a working copy."""

import logging
from typing import (
    List,
    Optional,
    Tuple,
)

import typer

from wrapp.datastructures.authentication import capture_auth
from wrapp.datastructures.catalog import Catalog
from wrapp.datastructures.command_context import (
    CommandParameters,
    context_from_params,
)
from wrapp.datastructures.patch import Patch
from wrapp.options import (
    AuthOption,
    DebugLevelFlag,
    InteractiveAuthFlag,
    JsonLoggingFlag,
    LogFileOption,
    VerboseFlag,
)
from wrapp.std.catalogs import (
    listed_files,
    verified_files,
)
from wrapp.std.closure import (
    compute_closure,
    read_root,
    with_index,
)
from wrapp.std.commands._cli import (
    run_cli,
    std_app,
)
from wrapp.std.commands.apply_patch import apply_std_patch
from wrapp.std.commands.install import (
    Changes,
    check_no_links,
    patch_for,
    plan_content_changes,
    planned_paths,
    store_changes,
)
from wrapp.std.model import Plan
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.logging import log_args
from wrapp.utils.utils import (
    FailedCommand,
)
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd

logger = logging.getLogger("omni.wrapp")


@std_app.command(name="uninstall")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_uninstall_command(
    package_id: str = typer.Argument(..., help="package_id of a direct dependency"),
    workspace: str = typer.Argument(..., help="Folder URL of the working folder"),
    path: Optional[str] = typer.Option(None, "--path", help="Install path, when the package is listed at several paths"),
    catalog: Optional[str] = typer.Option(
        None, "--catalog", help="File name of a catalog of WORKSPACE with the SHA-256 of every file; its files are then not hashed"
    ),
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    Remove the direct dependency PACKAGE_ID from WORKSPACE, with every file no remaining package lists.
    """
    context, _ = context_from_params()

    async def _uninstall_from_cli() -> None:
        loaded = await Catalog.load(catalog) if catalog else None
        await std_uninstall(package_id, workspace, path=path, catalog=loaded, context=context)

    await run_cli(f"std uninstall '{package_id}'", context, _uninstall_from_cli())


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_uninstall(
    package_id: str,
    workspace_url: str,
    *,
    path: Optional[str] = None,
    catalog: Optional[Catalog] = None,
    context: CommandParameters = CommandParameters(),
) -> None:
    """
    Remove the direct dependency ``package_id`` from the working folder at ``workspace_url``: its index
    entry, the carried folders nothing else reaches, and every file of its closure that no remaining BOM lists.
    Shared files survive. Nothing is deleted through a symbolic link: a link on a path it would delete is refused.
    This is ``std_plan_uninstall`` followed by ``std_apply_patch``.

    To protect local edits, the files that would be deleted are hashed first. A ``catalog`` of the working folder
    is trusted in their place (see ``std_status``): then no content file is read.

    :param package_id: ``package_id`` of the direct dependency.
    :param workspace_url: Folder URL of the working folder.
    :param path: The entry's install path, needed when the package is listed at several paths.
    :param catalog: A catalog of the working folder, trusted in place of hashing its files.
    :param context: Optionally, global configuration parameters.
    :raises FailedCommand: When the dependency is unknown or ambiguous, or files to be removed are locally modified.
    :raises StorageOperationError: When storage operations fail.
    """
    patch, install_path = await plan_uninstall(package_id, workspace_url, path=path, catalog=catalog, verify=False)
    await apply_std_patch(context, patch, f"Uninstalling '{package_id}'")
    logger.info(f"Uninstalled '{package_id}' ({install_path}) from '{workspace_url}'")


# No CLI command: the planning functions are a Python API in this release (a decided exception to the rule that every
# public function has a command).
@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_plan_uninstall(
    package_id: str,
    workspace_url: str,
    *,
    path: Optional[str] = None,
    catalog: Optional[Catalog] = None,
    verify: bool = False,
    context: CommandParameters = CommandParameters(),
) -> Plan[None]:
    """
    Plan what ``std_uninstall`` with the same arguments would do, and write nothing. The result is None, as
    ``std_uninstall`` returns nothing, with the patch that removes the dependency; ``std_apply_patch`` applies the
    patch on WRAPP's storage backends, and a caller with storage of its own applies it itself.

    Only the ``.metadata/`` files of the working folder are read and, to protect local edits, the content files
    that would be deleted. Those are hashed where they are, unless ``catalog`` says what is in the working folder:
    then no content file is read.

    The patch holds delete operations for the content no remaining package lists and for the carried metadata that
    is no longer reachable, and a create-file operation for the new dependency index, or a delete operation for it
    when no dependency is left.

    :param package_id: ``package_id`` of the direct dependency.
    :param workspace_url: Folder URL of the working folder. Its ``.metadata/`` files must be readable there.
    :param path: The entry's install path, needed when the package is listed at several paths.
    :param catalog: A catalog of the working folder, trusted in place of hashing its files (see ``std_status``).
    :param verify: With ``catalog``, hash the files it lists again where they are.
    :param context: Optionally, global configuration parameters.
    :return: None and the patch.
    :raises FailedCommand: When the dependency is unknown or ambiguous, or files to be removed are locally modified.
    :raises StorageOperationError: When storage operations fail.
    """
    patch, _install_path = await plan_uninstall(package_id, workspace_url, path=path, catalog=catalog, verify=verify)
    return Plan(result=None, patch=patch)


async def plan_uninstall(
    package_id: str, workspace_url: str, *, path: Optional[str], catalog: Optional[Catalog], verify: bool
) -> Tuple[Patch, str]:
    """The patch :func:`std_plan_uninstall` returns, and the install path of the dependency it removes."""
    folder = listed_files(catalog, workspace_url) if catalog is not None else None
    if folder is not None and verify:
        folder = await verified_files(workspace_url, folder)
    root = await read_root(workspace_url)
    if root is None or not root.is_working_folder:
        raise FailedCommand(f"'{workspace_url}' is not a working folder")
    candidates = [e for e in root.dependencies() if e.package_id == package_id and (path is None or e.resolved_install_path == path)]
    if not candidates:
        where = f" at '{path}'" if path is not None else ""
        raise FailedCommand(f"'{workspace_url}' has no dependency '{package_id}'{where}")
    if len(candidates) > 1:
        paths = ", ".join(repr(e.resolved_install_path) for e in candidates)
        raise FailedCommand(f"'{package_id}' is installed at several paths in '{workspace_url}' ({paths}); select one with its path")
    entry = candidates[0]

    assert root.index is not None
    new_index = root.index.model_copy(update={"dependencies": [e for e in root.dependencies() if e.key != entry.key]})
    new_root = with_index(root, new_index)
    old_closure, new_closure = compute_closure(root), compute_closure(new_root)
    _added, removed = store_changes(root, new_root)
    changes = Changes(
        old_closure=old_closure,
        new_closure=new_closure,
        store_deletes=removed,
        index_bytes=new_index.to_json_bytes() if new_index.dependencies else b"",
    )
    await check_no_links(workspace_url, planned_paths(changes), f"Uninstalling '{package_id}'")
    try:
        _writes, deletes = await plan_content_changes(workspace_url, old_closure, new_closure, {}, folder)
    except FailedCommand as e:
        raise FailedCommand(f"Uninstalling '{package_id}' is refused: {e}") from e
    return await patch_for(workspace_url, changes, {}, deletes, {}), entry.resolved_install_path
